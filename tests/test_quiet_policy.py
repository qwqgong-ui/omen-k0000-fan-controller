import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from omen_k0000_fan_controller.cli import (
    DEFAULT_CONFIG, FanCurve, FanWriter, Scheduler, SensorReader,
)


class QuietPolicyTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.paths = tuple(self.directory / name for name in ("pwm1", "pwm2"))
        self.enable = self.directory / "pwm1_enable"
        for path in (*self.paths, self.enable):
            path.write_text("0\n")
        self.curve = FanCurve.from_platform_json(DEFAULT_CONFIG, "performance")
        self.writer = FanWriter(
            self.paths, self.enable, 58, False, True, decrease_delay=0.5,
        )
        self.reader = SensorReader(
            {}, ("CPU", "GPU", "SPD", "IR"), "active-only", 10,
            simulate={"CPU": 40.0, "SPD": 48.0},
        )
        self.scheduler = Scheduler(self.curve, self.reader, self.writer, 10)

    def outputs(self):
        return tuple(int(path.read_text()) for path in self.paths)

    def test_30_or_below_runs_cpu_at_calibrated_800_and_stops_gpu(self):
        self.reader.simulate = {"CPU": 28.0, "SPD": 30.0}
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (40, 0))
        # Model the two integer round trips in hp-wmi with max_rpm=58.
        level = 40 * 58 // 255
        self.assertEqual((level * 255 // 58) * 58 // 255, 8)

    def test_ultra_quiet_hysteresis_holds_until_38_then_exits_immediately(self):
        self.reader.simulate = {"CPU": 28.0, "SPD": 30.0}
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (40, 0))

        # Inside the [30 C .. 38 C) hysteresis band: keep 800 RPM.
        self.reader.simulate["CPU"] = 36.0
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (40, 0))

        # Raw temp hits 38 C: immediately step up to 1500 RPM without waiting for EWMA.
        self.reader.simulate["CPU"] = 38.0
        reading = self.scheduler.tick()
        self.assertLess(reading.smoothed["CPU"], 38.0)
        self.assertEqual(self.outputs(), (71, 0))

    def test_ultra_quiet_exits_immediately_when_spd_reaches_40(self):
        self.reader.simulate = {"CPU": 25.0, "SPD": 35.0}
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (40, 0))

        self.reader.simulate["SPD"] = 40.0
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (71, 0))

    @patch("omen_k0000_fan_controller.cli.time.monotonic")
    def test_cooling_to_ultra_quiet_waits_for_decrease_hold(self, monotonic):
        monotonic.return_value = 100.0
        self.reader.simulate = {"CPU": 40.0, "SPD": 30.0}
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (71, 0))

        # Drop raw & EWMA below 30 C; hold 0.5s before stepping down 1500 -> 800 RPM.
        self.reader.simulate["CPU"] = 25.0
        self.scheduler.filter.values["CPU"] = 25.0
        monotonic.return_value = 100.2
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (71, 0))

        monotonic.return_value = 100.8
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (40, 0))

    def test_40_degrees_runs_cpu_at_calibrated_1500_and_stops_gpu(self):
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (71, 0))
        # Model the two integer round trips in hp-wmi with max_rpm=58.
        level = 71 * 58 // 255
        self.assertEqual((level * 255 // 58) * 58 // 255, 15)

    @patch("omen_k0000_fan_controller.cli.time.sleep")
    def test_single_fan_hysteresis_and_52_raw_restarts_gpu_immediately(self, sleep):
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (71, 0))

        # Inside the [44 C .. 52 C) hysteresis band: stay in single-fan 1500 RPM.
        self.reader.simulate["CPU"] = 48.0
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (71, 0))

        # Crossing 52 C restarts the second fan immediately without waiting for EWMA or delay.
        self.reader.simulate["CPU"] = 52.0
        reading = self.scheduler.tick()
        self.assertLess(reading.smoothed["CPU"], 52.0)
        self.assertEqual(self.outputs(), (92, 92))
        sleep.assert_not_called()

    def test_gpu_at_threshold_also_uses_both_fans(self):
        self.reader.simulate["GPU"] = 45.0
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (92, 92))

    def test_spd_55_overrides_quiet_policy(self):
        self.reader.simulate["SPD"] = 55.0
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (92, 92))

    def test_ir_higher_demand_is_preserved(self):
        self.reader.simulate["IR"] = 44.0
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (145, 145))

    def test_cool_ir_allows_ultra_quiet_and_exits_at_32(self):
        self.reader.simulate = {"CPU": 28.0, "SPD": 30.0, "IR": 27.0}
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (40, 0))

        self.reader.simulate["IR"] = 32.0
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (71, 0))

    @patch("omen_k0000_fan_controller.cli.time.monotonic")
    def test_ir_single_fan_hysteresis_exits_at_36_and_reenters_at_33(self, monotonic):
        monotonic.return_value = 100.0
        self.reader.simulate = {"CPU": 35.0, "SPD": 35.0, "IR": 32.0}
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (71, 0))

        # Inside [33 C .. 36 C) band while already single-fan: keep 1500 RPM single fan.
        self.reader.simulate["IR"] = 35.0
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (71, 0))

        # Reaching 36 C starts dual-fan immediately.
        self.reader.simulate["IR"] = 36.0
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (92, 92))

        # Dropping to 34 C stays in dual-fan (above 33 C re-entry threshold).
        self.reader.simulate["IR"] = 34.0
        self.scheduler.filter.values["IR"] = 34.0
        monotonic.return_value = 105.0
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (92, 92))

        # Dropping to 33 C waits for decrease_hold_s then returns to single-fan.
        self.reader.simulate["IR"] = 33.0
        self.scheduler.filter.values["IR"] = 33.0
        monotonic.return_value = 105.2
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (92, 92))

        monotonic.return_value = 106.0
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (71, 0))

    def test_ir_smooth_ramp_47_and_50(self):
        self.reader.simulate = {"CPU": 35.0, "SPD": 35.0, "IR": 47.0}
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (185, 185))

        self.reader.simulate["IR"] = 50.5
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (255, 255))

    def test_ir_interval_caches_reads_and_falls_back_on_error(self):
        ir_file = self.directory / "temp1_input"
        ir_file.write_text("27000\n")
        reader = SensorReader(
            paths={"IR": (ir_file,)},
            enabled=("IR",),
            gpu_temp_policy="active-only",
            spd_interval=10.0,
            ir_interval=5.0,
        )

        with (
            patch(
                "omen_k0000_fan_controller.cli.read_temp_c",
                side_effect=[27.0, 31.0, OSError("transient")],
            ) as mock_read,
            patch(
                "omen_k0000_fan_controller.cli.time.monotonic",
                side_effect=[100.0, 103.0, 105.0, 110.5],
            ),
        ):
            self.assertEqual(reader.read(), {"IR": 27.0})
            self.assertEqual(reader.read(), {"IR": 27.0})
            self.assertEqual(reader.read(), {"IR": 31.0})
            self.assertEqual(reader.read(), {"IR": 31.0})

        self.assertEqual(mock_read.call_count, 3)

    def test_high_temperature_keeps_maximum_cooling(self):
        self.reader.simulate["CPU"] = 95.0
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (255, 255))

    @patch("omen_k0000_fan_controller.cli.time.sleep")
    def test_gpu_channel_updates_when_primary_pwm_is_unchanged(self, sleep):
        writer = FanWriter(
            self.paths, self.enable, 58, False, True, decrease_delay=0.5,
        )
        writer.apply_level(15, single_fan=False)
        writer.apply_level(15, single_fan=True)
        self.assertEqual(self.outputs(), (71, 0))
        sleep.assert_called_once_with(0.5)
        sleep.reset_mock()
        writer.apply_level(15, single_fan=False)
        self.assertEqual(self.outputs(), (71, 71))
        sleep.assert_not_called()

    def test_explicit_reverse_order_still_keeps_cpu_fan(self):
        writer = FanWriter(self.paths[::-1], self.enable, 58, False, True, 0)
        writer.apply_level(15, single_fan=True)
        self.assertEqual(self.outputs(), (71, 0))
        writer.apply_level(8, single_fan=True)
        self.assertEqual(self.outputs(), (40, 0))

    def test_cleanup_restores_automatic_mode(self):
        self.scheduler.tick()
        self.writer.cleanup()
        self.assertEqual(self.enable.read_text().strip(), "2")

    def test_only_spd_reading_cannot_stop_gpu(self):
        self.reader.simulate = {"SPD": 30.0}
        self.scheduler.tick()
        self.assertEqual(self.outputs(), (71, 71))

    def test_legacy_single_pwm_stays_nonzero(self):
        writer = FanWriter(self.paths[0], self.enable, 58, False, True, 0)
        writer.apply_level(15, single_fan=True)
        self.assertEqual(self.paths[0].read_text().strip(), "71")
        writer.apply_level(8, single_fan=True)
        self.assertEqual(self.paths[0].read_text().strip(), "40")


if __name__ == "__main__":
    unittest.main()
