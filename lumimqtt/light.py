"""
LUMI light control
"""
import asyncio as aio
import colorsys
import logging
import math
import os
import typing as ty

from .device import Device

logger = logging.getLogger(__name__)


class LED(Device):
    """
    LED control
    """
    def __init__(self, name, device_dir):
        brightness_dev = os.path.join(device_dir, 'brightness')
        super().__init__(name, brightness_dev)
        self.brightness = int(self.read_raw(self.device_file))
        max_brightness_dev = os.path.join(device_dir, 'max_brightness')
        self.max_brightness = int(self.read_raw(max_brightness_dev))

    async def write(self, value: int):
        with open(self.device_file, 'w') as f:
            f.write(f'{value}\n')


class Light(Device):
    """
    Light control
    """
    COLOR_MODE = 'rgb'
    BRIGHTNESS = True
    MAX_DURATION_SECONDS = 3600
    SOLAR = ('Sunrise', 'Sunset')
    SOLAR_DURATION = 900
    EFFECTS = ('None', 'Flashing', 'Pulsing', 'Rainbow', 'Beacon') + SOLAR

    def __init__(self, name, devices: dict, topic):
        super().__init__(name, None, topic)
        self.red = LED(f'{name}_red', devices['red'])
        self.green = LED(f'{name}_green', devices['green'])
        self.blue = LED(f'{name}_blue', devices['blue'])

        self.leds = {
            'r': self.red,
            'g': self.green,
            'b': self.blue,
        }

        self._animation: ty.Optional[aio.Task] = None
        self._command = 0
        self.state: ty.Dict[str, ty.Any] = {
            'state': 'ON' if any((self.red.brightness,
                                 self.green.brightness,
                                 self.blue.brightness)) else 'OFF',
            'effect': 'None',
            'brightness': 255,
            'color': {},
            'color_mode': self.COLOR_MODE,
        }
        for c, led in self.leds.items():
            self.state['color'][c] = int(
                led.brightness / led.max_brightness * 255)

    @property
    def topic_set(self):
        return f'{self.topic}/set'

    async def set(self, value: dict, transition_period: float):
        effect = value.get('effect', self.state['effect'])
        if effect in self.SOLAR and 'effect' not in value:
            effect = 'None'
        if effect not in self.EFFECTS:
            logger.warning('Unknown light effect: %r', effect)
            return
        flash = value.get('flash', 0)
        if (isinstance(flash, bool) or
                not isinstance(flash, (int, float)) or
                not 0 <= flash <= self.MAX_DURATION_SECONDS):
            logger.warning('Invalid flash duration: %r', flash)
            return
        color = value.get('color', self.state['color'])
        brightness = value.get('brightness', self.state['brightness'])
        if (not isinstance(color, dict) or
                not all(isinstance(color.get(c), int) and 0 <= color[c] <= 255
                        for c in self.leds) or
                not isinstance(brightness, (int, float)) or
                not 0 <= brightness <= 255):
            logger.warning('Invalid RGB color or brightness')
            return
        state = value.get('state', self.state['state'])
        if not isinstance(state, str) or state.upper() not in ('ON', 'OFF'):
            logger.warning('Invalid light state: %r', state)
            return
        transition = value.get('transition', transition_period)
        if (isinstance(transition, bool) or
                not isinstance(transition, (int, float)) or
                not 0 <= transition <= self.MAX_DURATION_SECONDS):
            logger.warning('Invalid transition duration: %r', transition)
            return
        # MQTT commands run concurrently. Only the newest may keep writing.
        self._command += 1
        command = self._command
        if self._animation is not None:
            self._animation.cancel()
            await aio.gather(self._animation, return_exceptions=True)
            if command != self._command:
                return
            self._animation = None
        if flash and value.get('state', 'ON').upper() != 'OFF':
            self._animation = aio.create_task(self._animate(value))
            return

        target_brightness = brightness
        start_brightness = self.state['brightness']
        start_color = self.state['color']

        # workaround for openhab light switch
        if 'color' in value and not any(color[c] for c in self.leds):
            color = self.state['color']
            state = 'OFF'

        if self.state['state'].lower() == 'off':
            start_brightness = 0
            if color['r'] == 0 and color['g'] == 0 and color['b'] == 0:
                color = dict.fromkeys(self.leds, 255)
        if state.lower() == 'off':
            brightness = 0
            effect = 'None'

        if effect in self.SOLAR:
            self._duration = value.get('transition', self.SOLAR_DURATION)
            self._peak = (brightness if effect == 'Sunset' else
                          value.get('brightness', 255))
            self._start = aio.get_running_loop().time()
            self.state['effect'] = effect
            self.state['state'] = 'ON'
            await self._solar_frame(0 if self._duration else 1)
            if self._duration:
                self._animation = aio.create_task(self._animate())
            return

        def color_repr(color: dict):
            return f'#{color["r"]:02x}{color["g"]:02x}{color["b"]:02x}'

        logger.info(f'Change light from {self.state["state"]} '
                    f'{start_brightness} {color_repr(start_color)} '
                    f'to {state} {brightness} {color_repr(color)}')

        if transition:
            steps = int(12 * transition)
            if steps < 1:
                steps = 1
            delay = transition / steps / 3
            for step_num in range(1, steps):
                for c, led in self.leds.items():
                    step = (color[c] * brightness / 255 -
                            start_color[c] * start_brightness / 255) / steps
                    next_value = (start_color[c] * start_brightness / 255 +
                                  step * step_num) / 255 * led.max_brightness
                    next_value = int(min(max(next_value, 0),
                                         led.max_brightness))  # normalize
                    await led.write(next_value)
                await aio.sleep(delay)
                if command != self._command:
                    return

        await self._render(color, brightness)

        self.state = {
            'state': state,
            'effect': effect,
            'brightness': target_brightness,
            'color': color,
            'color_mode': self.COLOR_MODE,
        }
        if effect != 'None':
            self._animation = aio.create_task(self._animate())

    async def _render(self, color, brightness):
        for c, led in self.leds.items():
            next_value = color[c] / 255 * led.max_brightness * brightness / 255
            next_value = int(min(max(next_value, 0),
                                 led.max_brightness))  # normalize
            await led.write(next_value)

    async def _solar_frame(self, progress):
        # Quadratic brightness, linear RGB from amber to warm white.
        sunset = self.state['effect'] == 'Sunset'
        if sunset and progress == 1:
            white = {'r': 255, 'g': 230, 'b': 187}
            await self._render(white, 0)
            self.state.update(state='OFF', effect='None', color=white,
                              brightness=self._peak)
            return
        t = 1 - progress if sunset else progress
        color = {'r': 255, 'g': round(128 + 102 * t), 'b': round(187 * t)}
        low = min(3, self._peak)
        level = round(low + (self._peak - low) * t * t)
        await self._render(color, level)
        self.state.update(color=color, brightness=level)
        if progress == 1:
            self.state['effect'] = 'None'

    async def _solar(self):
        loop = aio.get_running_loop()
        interval = max(1 / 12, self._duration / 1024)
        while True:
            elapsed = loop.time() - self._start
            await self._solar_frame(min(1, elapsed / self._duration))
            if elapsed >= self._duration:
                return
            await aio.sleep(min(interval, self._duration - elapsed))

    async def _flash(self, value):
        color = value.get('color', self.state['color'])
        if not any(color.values()):
            color = dict.fromkeys(self.leds, 255)
        brightness = value.get('brightness', self.state['brightness'])
        loop = aio.get_running_loop()
        end = loop.time() + value['flash']
        on = True
        while loop.time() < end:
            await self._render(color, brightness if on else 0)
            await aio.sleep(min(0.5, end - loop.time()))
            on = not on

    async def _animate(self, flash=None):
        # Only the base color/brightness are published, never individual frames.
        effect = self.state['effect']
        color = self.state['color']
        brightness = self.state['brightness']
        frame = 0
        try:
            if flash:
                await self._flash(flash)
                if effect == 'None':
                    if self.state['state'].upper() == 'OFF':
                        brightness = 0
                    await self._render(color, brightness)
                    return
            if effect in self.SOLAR:
                await self._solar()
                return
            while True:
                level = brightness
                delay = 1 / 12
                if effect in ('Flashing', 'Beacon'):
                    if frame % 2:
                        level = 0
                    delay = (0.5 if effect == 'Flashing' else
                             (0.15, 0.15, 0.15, 1.55)[frame % 4])
                elif effect == 'Pulsing':
                    level *= (1 + math.cos(math.pi * (frame % 36) / 18)) / 2
                elif effect == 'Rainbow':
                    rgb = colorsys.hsv_to_rgb((frame % 144) / 144, 1, 255)
                    color = dict(zip('rgb', rgb))
                await self._render(color, level)
                frame += 1
                await aio.sleep(delay)
        except OSError:
            logger.exception('Cannot animate %s', self.name)
            self.state['effect'] = 'None'
