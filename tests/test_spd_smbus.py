from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from omen_k0000_fan_controller import cli


class SpdSmbusTests(unittest.TestCase):
    def test_decode_spd5118_temp_c(self) -> None:
        self.assertAlmostEqual(cli.decode_spd5118_temp_c(0xF8, 0x01), 31.5)
        self.assertAlmostEqual(cli.decode_spd5118_temp_c(0x08, 0x02), 32.5)
        self.assertAlmostEqual(cli.decode_spd5118_temp_c(0x20, 0x03), 50.0)
        self.assertAlmostEqual(cli.decode_spd5118_temp_c(0x00, 0x00), 0.0)
        self.assertAlmostEqual(cli.decode_spd5118_temp_c(0xFC, 0x1F), -0.25)
        self.assertAlmostEqual(cli.decode_spd5118_temp_c(0x60, 0x1F), -10.0)

    def test_discover_spd5118_smbus_sensors_filters_valid_chips(self) -> None:
        regs = {
            (Path("/dev/i2c-13"), 0x50, 0x00): 0x51,
            (Path("/dev/i2c-13"), 0x50, 0x01): 0x18,
            (Path("/dev/i2c-13"), 0x50, 0x05): 0x03,
            (Path("/dev/i2c-13"), 0x52, 0x00): 0x51,
            (Path("/dev/i2c-13"), 0x52, 0x01): 0x18,
            (Path("/dev/i2c-13"), 0x52, 0x05): 0x00,  # no temp sensor bit
            (Path("/dev/i2c-13"), 0x54, 0x00): 0x51,
            (Path("/dev/i2c-13"), 0x54, 0x01): 0x19,  # wrong device ID
        }

        def fake_read(dev_path: Path, addr: int, reg: int) -> int:
            key = (dev_path, addr, reg)
            if key not in regs:
                raise OSError("no device")
            return regs[key]

        with (
            mock.patch.object(
                cli, "find_smbus_dev_paths", return_value=[Path("/dev/i2c-13")]
            ),
            mock.patch.object(cli, "smbus_read_byte_data", side_effect=fake_read),
        ):
            found = cli.discover_spd5118_smbus_sensors()

        self.assertEqual(found, (cli.SpdSmbusSensor(Path("/dev/i2c-13"), 0x50),))

    def test_sensor_reader_reads_and_caches_smbus_spd(self) -> None:
        s1 = cli.SpdSmbusSensor(Path("/dev/i2c-13"), 0x50)
        s2 = cli.SpdSmbusSensor(Path("/dev/i2c-13"), 0x52)
        reader = cli.SensorReader(
            paths={"SPD": ()},
            enabled=("SPD",),
            gpu_temp_policy="active-only",
            spd_interval=10.0,
            spd_smbus_sensors=(s1, s2),
        )

        with (
            mock.patch.object(
                cli.SpdSmbusSensor,
                "read_c",
                autospec=True,
                side_effect=[31.5, 32.5, OSError("transient"), OSError("transient")],
            ) as mock_read,
            mock.patch.object(cli.time, "monotonic", side_effect=[100.0, 105.0, 111.0]),
        ):
            first = reader.read()
            second = reader.read()
            third = reader.read()

        self.assertEqual(first, {"SPD": 32.5})
        self.assertEqual(second, {"SPD": 32.5})
        self.assertEqual(third, {"SPD": 32.5})
        self.assertEqual(mock_read.call_count, 4)


if __name__ == "__main__":
    unittest.main()
