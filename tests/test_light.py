import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from lumimqtt.light import Light
from lumimqtt.lumimqtt import LumiMqtt


class TestLight(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.paths = {}
        for name in ('red', 'green', 'blue'):
            path = Path(temp.name) / name
            path.mkdir()
            (path / 'brightness').write_text('0')
            (path / 'max_brightness').write_text('255')
            self.paths[name] = path
        self.light = Light('light', self.paths, 'light')

    def rgb(self):
        return tuple(int((path / 'brightness').read_text())
                     for path in self.paths.values())

    def test_discovery(self):
        async def publish(message):
            self.assertEqual(message.topic_name,
                             'homeassistant/light/test/light/config')
            configs.append(json.loads(message.payload))

        async def check():
            server = LumiMqtt(
                'test', 'lumi/test', 'localhost', tls=False, verify_cert=True,
                auto_discovery=True, sensor_retain=False, sensor_threshold=0,
                sensor_debounce_period=0, light_transition_period=0,
                light_notification_period=0, legacy_color_mode=False)
            server.register(self.light)
            server._client.publish = publish
            await server.send_config()

        configs = []
        asyncio.run(check())
        config, = configs
        self.assertTrue(config['effect'])
        self.assertTrue(config['flash'])
        self.assertEqual(config['effect_list'], [
            'None', 'Flashing', 'Pulsing', 'Rainbow', 'Beacon'])

    def test_effects_from_cold_start(self):
        async def check():
            for effect in ('Flashing', 'Pulsing', 'Rainbow', 'Beacon'):
                with self.subTest(effect=effect):
                    await self.light.set({'state': 'ON', 'effect': effect,
                                          'brightness': 100}, 0)
                    self.assertEqual(self.light.state['state'], 'ON')
                    self.assertEqual(self.light.state['effect'], effect)
                    frames = set()
                    for _ in range(14):
                        await asyncio.sleep(0.05)
                        frames.add(self.rgb())
                    self.assertGreater(len(frames), 1)
                    self.assertLessEqual(max(map(max, frames)), 100)
                    if effect == 'Rainbow':
                        self.assertTrue(any(r != g for r, g, b in frames))
                    elif effect == 'Pulsing':
                        self.assertTrue(any(0 < r < 100 for r, g, b in frames))
                    else:
                        self.assertEqual(frames, {(0, 0, 0), (100, 100, 100)})
                    await self.light.set({'state': 'OFF'}, 0)
                    self.assertEqual(self.light.state['effect'], 'None')
                    self.assertEqual(self.rgb(), (0, 0, 0))

        asyncio.run(check())

    def test_flash_restores_off_and_resumes_effect(self):
        async def check():
            for initial in ({'state': 'OFF'},
                            {'state': 'ON', 'effect': 'Rainbow'}):
                await self.light.set(initial, 0)
                original = self.light.state.copy()
                await self.light.set({'state': 'ON', 'flash': 0.1,
                                      'color': {'r': 0, 'g': 255, 'b': 0}}, 0)
                await asyncio.sleep(0)
                self.assertEqual(self.rgb(), (0, 255, 0))
                await asyncio.sleep(0.15)
                self.assertEqual(self.light.state, original)
                if initial['state'] == 'OFF':
                    self.assertEqual(self.rgb(), (0, 0, 0))
                else:
                    self.assertGreater(self.rgb()[0], 0)

        asyncio.run(check())

    def test_new_command_interrupts_transition(self):
        async def check():
            pending = asyncio.create_task(self.light.set(
                {'state': 'ON', 'effect': 'Beacon', 'transition': 3}, 0))
            await asyncio.sleep(0)
            await asyncio.wait_for(self.light.set({'state': 'OFF'}, 0), 0.3)
            await pending
            self.assertEqual(self.rgb(), (0, 0, 0))
            self.assertEqual(self.light.state['effect'], 'None')

        asyncio.run(check())

    def test_invalid_state_or_transition_does_not_interrupt_effect(self):
        async def check():
            commands = [{'state': None}, {'state': 'unknown'}]
            commands.extend({'transition': t} for t in (
                None, 'bad', True, -1, float('nan'), float('inf'), 1e100))
            commands.extend([{'flash': 10**400}, {'flash': True}])
            for command in commands:
                with self.subTest(command=command):
                    await self.light.set(
                        {'state': 'ON', 'effect': 'Rainbow'}, 0)
                    await asyncio.sleep(0)
                    animation = self.light._animation
                    original = self.light.state.copy()
                    with self.assertLogs('lumimqtt.light', level='WARNING'):
                        await asyncio.wait_for(self.light.set(command, 0), 0.5)
                    self.assertIs(self.light._animation, animation)
                    self.assertIsNotNone(animation)
                    self.assertFalse(animation.done())
                    self.assertEqual(self.light.state, original)

        asyncio.run(check())

    def test_tiny_transition_and_mixed_case_state(self):
        async def check():
            await self.light.set({'state': 'On', 'transition': 0.001}, 0)
            self.assertEqual(self.rgb(), (255, 255, 255))
            await self.light.set({'state': 'oFf'}, 0)
            self.assertEqual(self.rgb(), (0, 0, 0))

        asyncio.run(check())

    def test_invalid_flash_does_not_interrupt_effect(self):
        async def check():
            await self.light.set({'state': 'ON', 'effect': 'Rainbow'}, 0)
            with self.assertLogs('lumimqtt.light', level='WARNING'):
                await self.light.set({'flash': 2, 'color': {'r': 255}}, 0)
                await asyncio.sleep(0.1)
            self.assertEqual(self.light.state['effect'], 'Rainbow')
            self.assertGreater(self.rgb()[1], 0)

        asyncio.run(check())

    def test_stop_restores_base_color_and_cancels_flash(self):
        async def check():
            await self.light.set({'state': 'ON', 'effect': 'Rainbow',
                                  'color': {'r': 0, 'g': 0, 'b': 255}}, 0)
            await self.light.set({'brightness': 42}, 0)
            self.assertEqual(self.light.state['effect'], 'Rainbow')
            await self.light.set({'flash': 2}, 0)
            await asyncio.sleep(0)
            await self.light.set({'effect': 'None'}, 0)
            await asyncio.sleep(0.55)
            self.assertEqual(self.rgb(), (0, 0, 42))
            await self.light.set({'color': {'r': 0, 'g': 0, 'b': 0}}, 0)
            self.assertEqual(self.light.state['state'], 'OFF')

        asyncio.run(check())
