#!/usr/bin/env python3
"""
omen-k0000-fan-controller。

The scheduler consumes the OMEN Command Center platform JSON in this bundle and
drives the Linux hp-wmi hwmon PWM interface. Fan table values are firmware fan
levels; Linux exposes a 0..255 PWM value, so the writer scales the target level
against the loaded table maximum.
"""

from __future__ import annotations

import argparse
import ctypes
import fcntl
import json
import logging
import os
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union


ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "data/Hendricks_N20E.json"
DEFAULT_SENSORS = ("CPU", "GPU", "SPD", "IR")
DEFAULT_SPD_INTERVAL = 10.0
DEFAULT_IR_INTERVAL = 5.0
DEFAULT_DECREASE_DELAY = 0.5
I2C_SLAVE = 0x0703
I2C_SMBUS = 0x0720
I2C_SMBUS_READ = 1
I2C_SMBUS_BYTE_DATA = 2
SPD5118_ADDRS = range(0x50, 0x58)
SPD5118_REG_MR0 = 0x00
SPD5118_REG_MR1 = 0x01
SPD5118_REG_MR5 = 0x05
SPD5118_REG_TS_LSB = 0x31
SPD5118_REG_TS_MSB = 0x32
SPD5118_MR0_DEVICE_TYPE = 0x51
SPD5118_MR1_HUB_TS = 0x18
SPD5118_MIN_VALID_C = -40.0
SPD5118_MAX_VALID_C = 125.0
SINGLE_FAN_BELOW_C = 45.0
SINGLE_FAN_ENTER_C = 44.0
SINGLE_FAN_EXIT_C = 52.0
SINGLE_FAN_IR_ENTER_C = 33.0
SINGLE_FAN_IR_EXIT_C = 36.0
ULTRA_QUIET_ENTER_C = 30.0
ULTRA_QUIET_EXIT_C = 38.0
ULTRA_QUIET_SPD_LIMIT_C = 40.0
ULTRA_QUIET_IR_LIMIT_C = 32.0
STEP_DOWN_HYSTERESIS_C = 3.0
QUIET_FAN_LEVEL = 15
ULTRA_QUIET_FAN_LEVEL = 8

PROFILE_TO_JSON_KEY = {
    "default": "SwFanControlCustomDefault",
    "performance": "SwFanControlCustomPerformance",
    "fan-curve": "SwFanControlCustomFanCurve",
}

SENSOR_ORDER = ("CPU", "GPU", "SPD", "IR")
SPD_FAN_TABLE = [
    (0, QUIET_FAN_LEVEL),
    (55, 21),
    (60, 24),
    (65, 28),
    (70, 33),
    (75, 40),
    (80, 50),
    (85, 58),
]
IR_FAN_TABLE = [
    (0, QUIET_FAN_LEVEL),
    (36, 21),
    (39, 24),
    (42, 28),
    (44, 33),
    (47, 42),
    (50, 58),
]


@dataclass(frozen=True)
class SensorCandidate:
    kind: str
    path: Path
    score: int
    name: str
    label: str


@dataclass
class SensorReading:
    raw: Dict[str, float]
    smoothed: Dict[str, float]


@dataclass(frozen=True)
class FanCurve:
    profile: str
    lambda_increase: float
    lambda_decrease: float
    tables: Dict[str, List[Tuple[float, int]]]
    throttle_c: Optional[float]
    max_level: int

    @classmethod
    def from_platform_json(cls, path: Path, profile: str) -> "FanCurve":
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)

        key = PROFILE_TO_JSON_KEY[profile]
        block = data[key]
        fan_table = block["FanTable"]
        tables = {
            "CPU": pair_table(
                fan_table["Fan_Table_CPU_Temperature_List"],
                fan_table["Fan_Table_CPU_Fan_Speed_List"],
            ),
            "GPU": pair_table(
                fan_table["Fan_Table_GPU_Temperature_List"],
                fan_table["Fan_Table_GPU_Fan_Speed_List"],
            ),
            "IR": pair_table(
                fan_table["Fan_Table_IR_Temperature_List"],
                fan_table["Fan_Table_IR_Fan_Speed_List"],
            ),
        }
        profile_max_level = max(level for table in tables.values() for _, level in table)
        for sensor in ("CPU", "GPU"):
            table = tables[sensor]
            # Keep the OEM curve at and above 45 C, including its implicit
            # first level below the first listed threshold.
            at_45 = table[0][1]
            for threshold, level in table:
                if threshold <= SINGLE_FAN_BELOW_C:
                    at_45 = level
            tables[sensor] = [
                (0.0, QUIET_FAN_LEVEL),
                (SINGLE_FAN_BELOW_C, at_45),
                *[(temp, level) for temp, level in table if temp > SINGLE_FAN_BELOW_C],
            ]
        tables["IR"] = clamp_level_table(IR_FAN_TABLE, profile_max_level)
        tables["SPD"] = clamp_level_table(SPD_FAN_TABLE, profile_max_level)
        levels = [level for table in tables.values() for _, level in table]
        throttle_key = (
            "temperatureThrottlingPerformance"
            if profile == "performance"
            else "temperatureThrottlingBalance"
        )
        return cls(
            profile=profile,
            lambda_increase=float(block["Lamda_Increase"]),
            lambda_decrease=float(block["Lamda_Decrease"]),
            tables=tables,
            throttle_c=float(data[throttle_key]) if throttle_key in data else None,
            max_level=max(levels),
        )

    def target_for(self, sensor: str, temp_c: float) -> int:
        table = self.tables[sensor]
        level = table[0][1]
        for threshold, next_level in table:
            if temp_c >= threshold:
                level = next_level
            else:
                break
        return level

    def target_level(self, temps: Mapping[str, float]) -> Tuple[int, Dict[str, int]]:
        per_sensor: Dict[str, int] = {}
        for sensor in SENSOR_ORDER:
            if sensor in temps:
                per_sensor[sensor] = self.target_for(sensor, temps[sensor])

        if not per_sensor:
            raise RuntimeError("no usable temperature readings")

        target = max(per_sensor.values())
        if self.throttle_c is not None:
            cpu_temp = temps.get("CPU")
            if cpu_temp is not None and cpu_temp >= self.throttle_c:
                target = self.max_level
        return target, per_sensor


class EwmaFilter:
    def __init__(self, lambda_increase: float, lambda_decrease: float) -> None:
        self.lambda_increase = lambda_increase
        self.lambda_decrease = lambda_decrease
        self.values: Dict[str, float] = {}

    def update(self, raw: Mapping[str, float]) -> Dict[str, float]:
        result: Dict[str, float] = {}
        for sensor, current in raw.items():
            previous = self.values.get(sensor)
            if previous is None:
                result[sensor] = current
                continue
            lam = self.lambda_increase if current >= previous else self.lambda_decrease
            result[sensor] = previous * lam + current * (1.0 - lam)
        self.values.update(result)
        return result


class _I2cSmbusData(ctypes.Union):
    _fields_ = [
        ("byte", ctypes.c_uint8),
        ("word", ctypes.c_uint16),
        ("block", ctypes.c_uint8 * 34),
    ]


class _I2cSmbusIoctlData(ctypes.Structure):
    _fields_ = [
        ("read_write", ctypes.c_uint8),
        ("command", ctypes.c_uint8),
        ("size", ctypes.c_uint32),
        ("data", ctypes.POINTER(_I2cSmbusData)),
    ]


@dataclass(frozen=True)
class SpdSmbusSensor:
    dev_path: Path
    addr: int

    @property
    def label(self) -> str:
        return f"smbus:{self.dev_path}@0x{self.addr:02x}"

    def read_c(self) -> float:
        lsb = smbus_read_byte_data(self.dev_path, self.addr, SPD5118_REG_TS_LSB)
        msb = smbus_read_byte_data(self.dev_path, self.addr, SPD5118_REG_TS_MSB)
        temp_c = decode_spd5118_temp_c(lsb, msb)
        if not (SPD5118_MIN_VALID_C <= temp_c <= SPD5118_MAX_VALID_C):
            raise OSError(f"out-of-range SPD5118 temperature: {temp_c:.2f} C")
        return temp_c


def smbus_read_byte_data(dev_path: Path, addr: int, reg: int) -> int:
    """Read one SMBus register byte without issuing any writes."""
    fd = os.open(str(dev_path), os.O_RDONLY)
    try:
        fcntl.ioctl(fd, I2C_SLAVE, addr)
        data = _I2cSmbusData()
        payload = _I2cSmbusIoctlData(
            read_write=I2C_SMBUS_READ,
            command=reg & 0xFF,
            size=I2C_SMBUS_BYTE_DATA,
            data=ctypes.pointer(data),
        )
        fcntl.ioctl(fd, I2C_SMBUS, payload)
        return int(data.byte)
    finally:
        os.close(fd)


def decode_spd5118_temp_c(lsb: int, msb: int) -> float:
    """Decode JEDEC JESD300 SPD5118 temperature registers (MR49/MR50)."""
    raw = ((msb & 0x1F) << 8) | (lsb & 0xFF)
    if raw & 0x1000:
        raw -= 0x2000
    return raw / 16.0


def find_smbus_dev_paths(i2c_sysfs_root: Path = Path("/sys/bus/i2c/devices")) -> List[Path]:
    paths: List[Path] = []
    if not i2c_sysfs_root.exists():
        return paths
    for entry in sorted(i2c_sysfs_root.glob("i2c-*")):
        suffix = entry.name[len("i2c-") :]
        if not suffix.isdigit():
            continue
        adapter_name = read_optional_text(entry / "name").lower()
        if "smbus" not in adapter_name:
            continue
        dev_path = Path(f"/dev/{entry.name}")
        if dev_path.exists():
            paths.append(dev_path)
    return paths


def discover_spd5118_smbus_sensors(
    i2c_sysfs_root: Path = Path("/sys/bus/i2c/devices"),
) -> Tuple[SpdSmbusSensor, ...]:
    """Fallback read-only SPD5118 discovery when kernel hwmon cannot bind (e.g. SPD_WD)."""
    found: List[SpdSmbusSensor] = []
    for dev_path in find_smbus_dev_paths(i2c_sysfs_root):
        for addr in SPD5118_ADDRS:
            try:
                mr0 = smbus_read_byte_data(dev_path, addr, SPD5118_REG_MR0)
                mr1 = smbus_read_byte_data(dev_path, addr, SPD5118_REG_MR1)
                if mr0 != SPD5118_MR0_DEVICE_TYPE or mr1 != SPD5118_MR1_HUB_TS:
                    continue
                mr5 = smbus_read_byte_data(dev_path, addr, SPD5118_REG_MR5)
                if not (mr5 & 0x01):
                    continue
            except OSError:
                continue
            found.append(SpdSmbusSensor(dev_path=dev_path, addr=addr))
    return tuple(found)


class SensorReader:
    def __init__(
        self,
        paths: Mapping[str, Sequence[Path]],
        enabled: Sequence[str],
        gpu_temp_policy: str,
        spd_interval: float,
        simulate: Optional[Mapping[str, float]] = None,
        spd_smbus_sensors: Sequence[SpdSmbusSensor] = (),
        ir_interval: float = DEFAULT_IR_INTERVAL,
    ) -> None:
        self.paths = {sensor: tuple(sensor_paths) for sensor, sensor_paths in paths.items()}
        self.enabled = tuple(enabled)
        self.gpu_temp_policy = gpu_temp_policy
        self.spd_interval = max(0.0, spd_interval)
        self.ir_interval = max(0.0, ir_interval)
        self.spd_smbus_sensors = tuple(spd_smbus_sensors)
        self.gpu_runtime_status_path = find_runtime_status_for_paths(self.paths.get("GPU", ()))
        self.gpu_skip_logged = False
        self.cached_readings: Dict[str, float] = {}
        self.last_read_at: Dict[str, float] = {}
        self.simulate = dict(simulate) if simulate else None

        if "GPU" in self.enabled and self.paths.get("GPU"):
            if self.gpu_temp_policy == "active-only":
                if self.gpu_runtime_status_path is not None:
                    logging.info(
                        "using GPU runtime status: %s", self.gpu_runtime_status_path
                    )
                else:
                    logging.warning(
                        "GPU runtime status not found; GPU temperature reads will be skipped"
                    )
        if (
            "SPD" in self.enabled
            and (self.paths.get("SPD") or self.spd_smbus_sensors)
            and self.spd_interval > 0
        ):
            logging.info("SPD temperature read interval: %.1fs", self.spd_interval)
        if "IR" in self.enabled and self.paths.get("IR") and self.ir_interval > 0:
            logging.info("IR temperature read interval: %.1fs", self.ir_interval)

    @classmethod
    def discover(
        cls,
        enabled: Sequence[str],
        cpu_path: Optional[str],
        gpu_path: Optional[str],
        spd_paths: Optional[Sequence[str]],
        ir_path: Optional[str],
        gpu_temp_policy: str,
        spd_interval: float,
        simulate: Optional[Mapping[str, float]],
        ir_interval: float = DEFAULT_IR_INTERVAL,
    ) -> "SensorReader":
        if simulate:
            return cls(
                {},
                enabled=enabled,
                gpu_temp_policy=gpu_temp_policy,
                spd_interval=spd_interval,
                simulate=simulate,
                ir_interval=ir_interval,
            )

        discovered = discover_temperature_sensors()
        explicit = {
            "CPU": tuple([Path(cpu_path)]) if cpu_path else (),
            "GPU": tuple([Path(gpu_path)]) if gpu_path else (),
            "SPD": tuple(parse_path_list(spd_paths)),
            "IR": tuple([Path(ir_path)]) if ir_path else (),
        }
        paths: Dict[str, Tuple[Path, ...]] = {}
        for sensor in enabled:
            paths[sensor] = explicit[sensor] or discovered.get(sensor, ())

        spd_smbus_sensors: Tuple[SpdSmbusSensor, ...] = ()
        if "SPD" in enabled and not paths.get("SPD"):
            spd_smbus_sensors = discover_spd5118_smbus_sensors()
            if spd_smbus_sensors:
                logging.info(
                    "using read-only SMBus SPD5118 temperature sensor%s: %s",
                    "s" if len(spd_smbus_sensors) > 1 else "",
                    ", ".join(sensor.label for sensor in spd_smbus_sensors),
                )

        found = {key: sensor_paths for key, sensor_paths in paths.items() if sensor_paths}
        if not found and not spd_smbus_sensors:
            raise RuntimeError(
                "no enabled temperature sensors found; pass an explicit temp path or use --simulate"
            )

        for sensor, sensor_paths in found.items():
            logging.info(
                "using %s temperature sensor%s: %s",
                sensor,
                "s" if len(sensor_paths) > 1 else "",
                ", ".join(str(path) for path in sensor_paths),
            )
        missing = [
            sensor
            for sensor in enabled
            if not paths.get(sensor) and not (sensor == "SPD" and spd_smbus_sensors)
        ]
        if missing:
            logging.warning("missing sensors will be ignored: %s", ", ".join(missing))
        return cls(
            paths,
            enabled=enabled,
            gpu_temp_policy=gpu_temp_policy,
            spd_interval=spd_interval,
            spd_smbus_sensors=spd_smbus_sensors,
            ir_interval=ir_interval,
        )

    def read(self) -> Dict[str, float]:
        if self.simulate is not None:
            return {
                sensor: self.simulate[sensor]
                for sensor in self.enabled
                if sensor in self.simulate
            }

        readings: Dict[str, float] = {}
        now = time.monotonic()
        for sensor, sensor_paths in self.paths.items():
            if sensor == "SPD" and not sensor_paths and self.spd_smbus_sensors:
                if not self.should_read_spd(now):
                    readings[sensor] = self.cached_readings[sensor]
                    continue
                values: List[float] = []
                failed_paths: List[str] = []
                for smbus_sensor in self.spd_smbus_sensors:
                    try:
                        values.append(smbus_sensor.read_c())
                    except OSError as exc:
                        failed_paths.append(f"{smbus_sensor.label}: {exc}")
                if values:
                    value = max(values)
                    readings[sensor] = value
                    self.cached_readings[sensor] = value
                    self.last_read_at[sensor] = now
                elif sensor in self.cached_readings:
                    readings[sensor] = self.cached_readings[sensor]
                for failed_path in failed_paths:
                    logging.warning("failed to read %s from %s", sensor, failed_path)
                continue
            if not sensor_paths:
                continue
            if sensor == "GPU" and self.gpu_temp_policy == "active-only":
                if not self.gpu_is_runtime_active():
                    continue
            if sensor == "SPD" and not self.should_read_spd(now):
                readings[sensor] = self.cached_readings[sensor]
                continue
            if sensor == "IR" and not self.should_read_ir(now):
                readings[sensor] = self.cached_readings[sensor]
                continue
            values = []
            failed_paths = []
            for path in sensor_paths:
                try:
                    values.append(read_temp_c(path))
                except OSError as exc:
                    failed_paths.append(f"{path}: {exc}")
            if values:
                value = max(values)
                readings[sensor] = value
                if sensor in ("SPD", "IR"):
                    self.cached_readings[sensor] = value
                    self.last_read_at[sensor] = now
            elif sensor in ("SPD", "IR") and sensor in self.cached_readings:
                readings[sensor] = self.cached_readings[sensor]
            for failed_path in failed_paths:
                logging.warning("failed to read %s from %s", sensor, failed_path)
        return readings

    def should_read_spd(self, now: float) -> bool:
        if self.spd_interval <= 0 or "SPD" not in self.cached_readings:
            return True
        return now - self.last_read_at.get("SPD", 0.0) >= self.spd_interval

    def should_read_ir(self, now: float) -> bool:
        if self.ir_interval <= 0 or "IR" not in self.cached_readings:
            return True
        return now - self.last_read_at.get("IR", 0.0) >= self.ir_interval

    def gpu_is_runtime_active(self) -> bool:
        if self.gpu_runtime_status_path is None:
            if not self.gpu_skip_logged:
                logging.debug("skipping GPU temperature read: no runtime_status path")
                self.gpu_skip_logged = True
            return False

        status = read_optional_text(self.gpu_runtime_status_path)
        if status == "active":
            self.gpu_skip_logged = False
            return True

        if not self.gpu_skip_logged:
            logging.debug("skipping GPU temperature read: runtime_status=%s", status)
            self.gpu_skip_logged = True
        return False


class FanWriter:
    def __init__(
        self,
        pwm_path: Union[Path, Sequence[Path], None],
        pwm_enable_path: Optional[Path],
        max_level: int,
        dry_run: bool,
        restore_auto: bool,
        decrease_delay: float = DEFAULT_DECREASE_DELAY,
    ) -> None:
        if pwm_path is None:
            self.pwm_paths: Tuple[Path, ...] = ()
        elif isinstance(pwm_path, Path):
            self.pwm_paths = (pwm_path,)
        else:
            self.pwm_paths = tuple(pwm_path)
        self.pwm_enable_path = pwm_enable_path
        self.max_level = max_level
        self.dry_run = dry_run
        self.restore_auto = restore_auto
        self.decrease_delay = max(0.0, decrease_delay)
        self.last_pwm: Optional[int] = None
        self.last_pwms: Optional[Tuple[int, ...]] = None
        self.manual_enabled = False

    @classmethod
    def discover(
        cls,
        hwmon: Optional[str],
        pwm: Optional[str],
        pwm_enable: Optional[str],
        max_level: int,
        dry_run: bool,
        restore_auto: bool,
        decrease_delay: float = DEFAULT_DECREASE_DELAY,
    ) -> "FanWriter":
        pwm_paths = (
            tuple(Path(part.strip()) for part in pwm.split(",") if part.strip())
            if pwm
            else ()
        )
        enable_path = Path(pwm_enable) if pwm_enable else None

        if pwm is not None and not pwm_paths:
            raise RuntimeError("--pwm was supplied without a path")

        if bool(pwm_paths) != (enable_path is not None):
            raise RuntimeError("--pwm and --pwm-enable must be supplied together")

        if not pwm_paths:
            hwmon_path = Path(hwmon) if hwmon else find_hp_hwmon()
            if hwmon_path is not None:
                pwm_paths = find_pwm_paths(hwmon_path)
                enable_path = hwmon_path / "pwm1_enable"

        if not pwm_paths or enable_path is None:
            if dry_run:
                logging.warning("hp-wmi PWM not found; dry-run will only print decisions")
                return cls(
                    None,
                    None,
                    max_level,
                    dry_run,
                    restore_auto,
                    decrease_delay,
                )
            raise RuntimeError(
                "hp-wmi PWM not found; ensure the kernel hp-wmi hwmon support is loaded"
            )

        logging.info(
            "using fan PWM: %s", ", ".join(str(path) for path in pwm_paths)
        )
        logging.info("using fan PWM mode: %s", enable_path)
        return cls(
            pwm_paths,
            enable_path,
            max_level,
            dry_run,
            restore_auto,
            decrease_delay,
        )

    def apply_level(self, level: int, single_fan: bool = False) -> int:
        clamped = max(0, min(level, self.max_level))
        pwm = round((clamped / self.max_level) * 255) if self.max_level > 0 else 0
        pwm = max(0, min(pwm, 255))
        if clamped in (QUIET_FAN_LEVEL, ULTRA_QUIET_FAN_LEVEL) and self.max_level > 0:
            # hp-wmi converts PWM -> level -> PWM -> level with integer
            # truncation. One extra level before the first conversion yields
            # the requested RPM (PWM 71 -> 1500 RPM, PWM 40 -> 800 RPM with
            # the 58-level table).
            pwm = min(255, ((clamped + 1) * 255 + self.max_level - 1) // self.max_level)
        primary = next((path for path in self.pwm_paths if path.name == "pwm1"), None)
        primary = primary or (self.pwm_paths[0] if self.pwm_paths else None)
        pwms = tuple(
            0 if single_fan and path != primary else pwm for path in self.pwm_paths
        ) or (pwm,)

        if self.dry_run:
            # The live path below only writes when pwm moves; say so on the
            # same terms rather than restating an unchanged target once per
            # --interval, which at the default is 86,400 lines a day.
            if pwms != self.last_pwms:
                logging.info("dry-run: target level=%s pwm_channels=%s", clamped, pwms)
            self.last_pwm = pwm
            self.last_pwms = pwms
            return pwm

        assert self.pwm_paths
        assert self.pwm_enable_path is not None
        if not self.manual_enabled:
            write_text(self.pwm_enable_path, "1\n")
            self.manual_enabled = True
        if pwms != self.last_pwms:
            if (
                self.last_pwms is not None
                and any(new < old for new, old in zip(pwms, self.last_pwms))
                and not any(new > old for new, old in zip(pwms, self.last_pwms))
                and self.decrease_delay > 0
            ):
                logging.debug(
                    "delaying fan decrease by %.3fs: pwm %s -> %s",
                    self.decrease_delay,
                    self.last_pwm,
                    pwm,
                )
                time.sleep(self.decrease_delay)
            for path, channel_pwm in zip(self.pwm_paths, pwms):
                write_text(path, f"{channel_pwm}\n")
            self.last_pwm = pwm
            self.last_pwms = pwms
        return pwm

    def cleanup(self) -> None:
        if self.dry_run or not self.restore_auto or self.pwm_enable_path is None:
            return
        try:
            write_text(self.pwm_enable_path, "2\n")
            logging.info("restored hp-wmi fan mode to automatic")
        except OSError as exc:
            logging.warning("failed to restore automatic fan mode: %s", exc)


class PlatformProfile:
    def __init__(self, requested: str, dry_run: bool) -> None:
        self.requested = requested
        self.dry_run = dry_run
        self.path = Path("/sys/firmware/acpi/platform_profile")
        self.choices_path = Path("/sys/firmware/acpi/platform_profile_choices")

    def apply(self) -> None:
        if self.requested == "keep":
            return
        if not self.path.exists() or not self.choices_path.exists():
            logging.warning("platform_profile sysfs interface is not available")
            return
        choices = self.choices_path.read_text(encoding="utf-8").split()
        if self.requested not in choices:
            logging.warning(
                "platform profile %s not supported; choices: %s",
                self.requested,
                ", ".join(choices),
            )
            return
        if self.dry_run:
            logging.info("dry-run: would set platform_profile=%s", self.requested)
            return
        write_text(self.path, f"{self.requested}\n")
        logging.info("set platform_profile=%s", self.requested)


def describe_reading(
    raw: Mapping[str, float],
    smoothed: Mapping[str, float],
    per_sensor: Mapping[str, int],
    level: int,
) -> str:
    """Render one reading, leaving out whatever the line already implies.

    ewma repeats raw once the filter has settled, which at idle is almost
    every line, and per_sensor repeats target_level whenever no single sensor
    is driving the curve on its own. Printing either in that state spends
    about half the record restating a value that is already on it.
    """
    raw_fmt = format_float_map(raw)
    smoothed_fmt = format_float_map(smoothed)
    parts = [f"raw={raw_fmt}"]
    if smoothed_fmt != raw_fmt:
        parts.append(f"ewma={smoothed_fmt}")
    if any(value != level for value in per_sensor.values()):
        parts.append(f"per_sensor={dict(per_sensor)}")
    return " ".join(parts)


class Scheduler:
    def __init__(
        self,
        curve: FanCurve,
        reader: SensorReader,
        writer: FanWriter,
        log_every: int,
        log_keepalive: float = 900.0,
    ) -> None:
        self.curve = curve
        self.reader = reader
        self.writer = writer
        self.filter = EwmaFilter(curve.lambda_increase, curve.lambda_decrease)
        self.log_every = log_every
        self.log_keepalive = max(0.0, log_keepalive)
        self.ticks = 0
        self.last_level: Optional[int] = None
        # Cache of the decision last written to the log. The heartbeat exists
        # to show what the loop decided, and the decision is (level, pwm) --
        # the raw temperatures move on every single sample, so gating on them
        # would let practically every heartbeat through.
        #
        # At the defaults (--interval 1, --log-every 10) an unchanged decision
        # was reprinted every ten seconds: 8,640 lines a day into a journal
        # capped at 50 MB, which evicts anything worth reading long before
        # anyone goes looking for it.
        self.last_logged_decision: Optional[Tuple[int, int, bool]] = None
        self.last_single_fan: Optional[bool] = None
        self.last_ultra_quiet: Optional[bool] = None
        self.last_log_at: Optional[float] = None
        # Non-blocking sustained hold for step-downs and quiet-tier transitions.
        self.decrease_hold_s = max(0.0, float(getattr(writer, "decrease_delay", 0.0)))
        if hasattr(writer, "decrease_delay"):
            writer.decrease_delay = 0.0
        self.pending_decrease_since: Optional[float] = None
        self.pending_single_since: Optional[float] = None
        self.pending_ultra_quiet_since: Optional[float] = None

    def tick(self) -> SensorReading:
        raw = self.reader.read()
        if not raw:
            raise RuntimeError("all temperature sensor reads failed")

        now = time.monotonic()
        smoothed = self.filter.update(raw)
        level, per_sensor = self.curve.target_level(smoothed)
        raw_level, raw_per_sensor = self.curve.target_level(raw)
        spd_peak = max(raw.get("SPD", 0.0), smoothed.get("SPD", 0.0))
        spd_ok = spd_peak < 55.0
        spd_ultra_ok = spd_peak < ULTRA_QUIET_SPD_LIMIT_C
        ir_peak = max(raw.get("IR", 0.0), smoothed.get("IR", 0.0))
        ir_ok = (
            per_sensor.get("IR", 0) <= QUIET_FAN_LEVEL
            and raw_per_sensor.get("IR", 0) <= QUIET_FAN_LEVEL
        )
        ir_ultra_ok = ir_peak < ULTRA_QUIET_IR_LIMIT_C
        core_temps = [
            temp
            for readings in (raw, smoothed)
            for sensor, temp in readings.items()
            if sensor not in ("SPD", "IR")
        ]
        peak_temp = max(core_temps) if core_temps else 100.0

        # 8 C hysteresis band on single-fan mode for CPU/GPU (enter <= 44 C,
        # exit >= 52 C) and 3 C band for IR/surface (enter <= 33 C, exit >= 36 C).
        if self.last_single_fan is True:
            single_fan = (
                "CPU" in raw
                and spd_ok
                and ir_ok
                and ir_peak < SINGLE_FAN_IR_EXIT_C
                and peak_temp < SINGLE_FAN_EXIT_C
            )
            self.pending_single_since = None
        else:
            want_single = (
                "CPU" in raw
                and spd_ok
                and ir_ok
                and ir_peak <= SINGLE_FAN_IR_ENTER_C
                and peak_temp <= SINGLE_FAN_ENTER_C
            )
            if want_single:
                if self.last_single_fan is None or self.decrease_hold_s <= 0:
                    single_fan = True
                else:
                    if self.pending_single_since is None:
                        self.pending_single_since = now
                    single_fan = (now - self.pending_single_since) >= self.decrease_hold_s
            else:
                self.pending_single_since = None
                single_fan = False

        # 8 C hysteresis band on ultra-quiet 800 RPM single-fan mode
        # (enter <= 30 C with SPD < 40 C and IR < 32 C, exit >= 38 C or
        # SPD >= 40 C or IR >= 32 C).
        # On 8A4D firmware, sending {0, 0} via WMI 0x2e resets to BIOS auto
        # (2100 RPM) and levels 1..2 trigger EC stall-recovery hunting; level 8
        # (800 RPM, PWM 40) is the lowest stable silent fan speed.
        if not single_fan:
            ultra_quiet = False
            self.pending_ultra_quiet_since = None
        elif self.last_ultra_quiet is True:
            ultra_quiet = spd_ultra_ok and ir_ultra_ok and peak_temp < ULTRA_QUIET_EXIT_C
            self.pending_ultra_quiet_since = None
        else:
            want_ultra_quiet = (
                spd_ultra_ok and ir_ultra_ok and peak_temp <= ULTRA_QUIET_ENTER_C
            )
            if want_ultra_quiet:
                if self.last_ultra_quiet is None or self.decrease_hold_s <= 0:
                    ultra_quiet = True
                else:
                    if self.pending_ultra_quiet_since is None:
                        self.pending_ultra_quiet_since = now
                    ultra_quiet = (
                        now - self.pending_ultra_quiet_since
                    ) >= self.decrease_hold_s
            else:
                self.pending_ultra_quiet_since = None
                ultra_quiet = False

        if single_fan:
            level = ULTRA_QUIET_FAN_LEVEL if ultra_quiet else QUIET_FAN_LEVEL
            self.pending_decrease_since = None
        else:
            if level <= QUIET_FAN_LEVEL:
                level = max(level, raw_level)
            # Instant ramp-up; hysteresis (3 C) + sustained hold on step-down.
            if self.last_level is not None and level < self.last_level:
                hyst_temps = {k: v + STEP_DOWN_HYSTERESIS_C for k, v in smoothed.items()}
                hyst_level, _ = self.curve.target_level(hyst_temps)
                if hyst_level >= self.last_level:
                    level = self.last_level
                    self.pending_decrease_since = None
                elif self.decrease_hold_s > 0:
                    if self.pending_decrease_since is None:
                        self.pending_decrease_since = now
                    if (now - self.pending_decrease_since) < self.decrease_hold_s:
                        level = self.last_level
                    else:
                        self.pending_decrease_since = None
                else:
                    self.pending_decrease_since = None
            else:
                self.pending_decrease_since = None

        pwm = self.writer.apply_level(level, single_fan=single_fan)
        decision = (level, pwm, single_fan)
        changed = level != self.last_level or single_fan != self.last_single_fan
        # A heartbeat tick only earns a line when the decision has moved since
        # the one on the last line; the keepalive covers the long quiet
        # stretches so silence stays distinguishable from a stalled loop.
        heartbeat = (
            self.ticks % self.log_every == 0
            and decision != self.last_logged_decision
        )
        keepalive = (
            self.log_keepalive > 0
            and self.last_log_at is not None
            and now - self.last_log_at >= self.log_keepalive
        )
        if changed or heartbeat or keepalive or self.last_log_at is None:
            logging.info(
                "temps %s target_level=%s pwm=%s single_fan=%s",
                describe_reading(raw, smoothed, per_sensor, level),
                level,
                pwm,
                single_fan,
            )
            self.last_logged_decision = decision
            self.last_log_at = now
        self.last_level = level
        self.last_single_fan = single_fan
        self.last_ultra_quiet = ultra_quiet
        self.ticks += 1
        return SensorReading(raw=raw, smoothed=smoothed)


def pair_table(temps: Sequence[float], levels: Sequence[int]) -> List[Tuple[float, int]]:
    if len(temps) != len(levels):
        raise ValueError("temperature and fan-level lists have different lengths")
    return sorted((float(temp), int(level)) for temp, level in zip(temps, levels))


def clamp_level_table(
    table: Sequence[Tuple[float, int]], max_level: int
) -> List[Tuple[float, int]]:
    return sorted((float(temp), min(int(level), max_level)) for temp, level in table)


def read_temp_c(path: Path) -> float:
    value = float(path.read_text(encoding="utf-8").strip())
    return value / 1000.0 if abs(value) > 1000 else value


def write_text(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


def find_runtime_status_for_paths(paths: Sequence[Path]) -> Optional[Path]:
    for path in paths:
        runtime_status = find_runtime_status_for_path(path)
        if runtime_status is not None:
            return runtime_status
    return None


def find_runtime_status_for_path(path: Path) -> Optional[Path]:
    try:
        resolved = path.resolve()
    except OSError:
        return None

    fallback: Optional[Path] = None
    for parent in (resolved, *resolved.parents):
        runtime_status = parent / "power/runtime_status"
        if not runtime_status.exists():
            continue
        if fallback is None:
            fallback = runtime_status

        pci_class = read_optional_text(parent / "class").lower()
        if pci_class.startswith("0x03"):
            return runtime_status

    return fallback


def discover_temperature_sensors() -> Dict[str, Tuple[Path, ...]]:
    candidates: Dict[str, List[SensorCandidate]] = {sensor: [] for sensor in SENSOR_ORDER}
    for hwmon in Path("/sys/class/hwmon").glob("hwmon*"):
        name = read_optional_text(hwmon / "name").lower()
        for input_path in hwmon.glob("temp*_input"):
            stem = input_path.name[: -len("_input")]
            label = read_optional_text(hwmon / f"{stem}_label").lower()
            for candidate in score_temperature_candidate(name, label, input_path):
                candidates[candidate.kind].append(candidate)

    result: Dict[str, Tuple[Path, ...]] = {}
    for sensor, sensor_candidates in candidates.items():
        if not sensor_candidates:
            continue
        if sensor == "SPD":
            selected = tuple(sorted(candidate.path for candidate in sensor_candidates))
            result[sensor] = selected
            logging.debug("selected SPD temp candidates: %s", selected)
            continue
        best = max(sensor_candidates, key=lambda item: item.score)
        result[sensor] = (best.path,)
        logging.debug(
            "selected %s temp candidate: %s name=%s label=%s score=%s",
            sensor,
            best.path,
            best.name,
            best.label,
            best.score,
        )
    return result


def score_temperature_candidate(
    name: str, label: str, path: Path
) -> Iterable[SensorCandidate]:
    text = f"{name} {label}"

    cpu_score = 0
    if name in {"coretemp", "k10temp", "zenpower"}:
        cpu_score += 50
    if any(token in text for token in ("package", "tctl", "tdie", "cpu")):
        cpu_score += 30
    if "ccd" in text:
        cpu_score += 10
    if cpu_score:
        yield SensorCandidate("CPU", path, cpu_score, name, label)

    gpu_score = 0
    if name in {"amdgpu", "nvidia", "nouveau"}:
        gpu_score += 50
    if any(token in text for token in ("gpu", "junction", "edge", "hotspot")):
        gpu_score += 25
    if "junction" in text or "hotspot" in text:
        gpu_score += 10
    if gpu_score:
        yield SensorCandidate("GPU", path, gpu_score, name, label)

    spd_score = 0
    if name == "spd5118":
        spd_score += 80
    if "spd" in text or "dimm" in text or "memory" in text:
        spd_score += 30
    if spd_score:
        yield SensorCandidate("SPD", path, spd_score, name, label)

    ir_score = 0
    if any(token in text for token in ("ir", "surface", "skin", "ambient")):
        ir_score += 70
    if ir_score:
        yield SensorCandidate("IR", path, ir_score, name, label)


def find_pwm_paths(hwmon: Path) -> Tuple[Path, ...]:
    """Return every pwmN output of the hwmon node, ordered by channel.

    All channels must be written when switching between the quiet single-fan
    policy and the normal dual-fan curve. Older kernels expose only pwm1 and
    cannot control the two fans independently.
    """
    channels = []
    for path in hwmon.glob("pwm[0-9]*"):
        suffix = path.name[len("pwm") :]
        if not suffix.isdigit():
            continue
        channels.append((int(suffix), path))
    return tuple(path for _, path in sorted(channels))


def find_hp_hwmon() -> Optional[Path]:
    for hwmon in Path("/sys/class/hwmon").glob("hwmon*"):
        if read_optional_text(hwmon / "name") != "hp":
            continue
        if (hwmon / "pwm1").exists() and (hwmon / "pwm1_enable").exists():
            return hwmon
    return None


def read_optional_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def parse_simulate(value: Optional[str]) -> Optional[Dict[str, float]]:
    if not value:
        return None
    result: Dict[str, float] = {}
    for part in value.split(","):
        if not part:
            continue
        if "=" not in part:
            raise argparse.ArgumentTypeError(
                "simulate entries must look like CPU=80,GPU=70,SPD=55,IR=42"
            )
        key, raw_temp = part.split("=", 1)
        sensor = key.strip().upper()
        if sensor not in SENSOR_ORDER:
            raise argparse.ArgumentTypeError(f"unknown simulated sensor: {sensor}")
        result[sensor] = float(raw_temp)
    if not result:
        raise argparse.ArgumentTypeError("no simulated temperatures supplied")
    return result


def parse_path_list(values: Optional[Sequence[str]]) -> List[Path]:
    paths: List[Path] = []
    if not values:
        return paths
    for value in values:
        for part in value.split(","):
            path = part.strip()
            if path:
                paths.append(Path(path))
    return paths


def parse_sensors(value: str) -> Tuple[str, ...]:
    sensors: List[str] = []
    for part in value.split(","):
        sensor = part.strip().upper()
        if not sensor:
            continue
        if sensor == "ALL":
            return SENSOR_ORDER
        if sensor not in SENSOR_ORDER:
            raise argparse.ArgumentTypeError(f"unknown sensor: {sensor}")
        if sensor not in sensors:
            sensors.append(sensor)
    if not sensors:
        raise argparse.ArgumentTypeError("at least one sensor must be enabled")
    return tuple(sensors)


def format_float_map(values: Mapping[str, float]) -> Dict[str, float]:
    return {key: round(value, 1) for key, value in values.items()}


def check_board(ignore_board: bool, dry_run: bool) -> None:
    board = read_optional_text(Path("/sys/class/dmi/id/board_name"))
    if not board:
        logging.warning("unable to read DMI board_name")
        return
    if board == "8A4D":
        logging.info("detected supported board: %s", board)
        return
    message = f"detected board {board}, but this bundle targets 8A4D"
    if ignore_board or dry_run:
        logging.warning("%s", message)
        return
    raise RuntimeError(f"{message}; pass --ignore-board to override")


def dump_curve(curve: FanCurve) -> None:
    print(f"profile: {curve.profile}")
    print(f"lambda_increase: {curve.lambda_increase}")
    print(f"lambda_decrease: {curve.lambda_decrease}")
    print(f"throttle_c: {curve.throttle_c}")
    print(f"max_level: {curve.max_level}")
    for sensor in SENSOR_ORDER:
        print(sensor)
        for temp, level in curve.tables[sensor]:
            print(f"  {temp:g} C -> {level}")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="omen-k0000-fan-controller"
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument(
        "--profile",
        choices=sorted(PROFILE_TO_JSON_KEY),
        default="performance",
        help="fan table profile loaded from the OMEN platform JSON",
    )
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument(
        "--decrease-delay",
        type=float,
        default=DEFAULT_DECREASE_DELAY,
        help="seconds to wait before lowering PWM; default: 0.5",
    )
    parser.add_argument("--once", action="store_true", help="run a single scheduler tick")
    parser.add_argument("--dry-run", action="store_true", help="do not write sysfs")
    parser.add_argument("--dump-curve", action="store_true", help="print the loaded curve")
    parser.add_argument(
        "--sensors",
        type=parse_sensors,
        default=DEFAULT_SENSORS,
        help=(
            "comma-separated sensors to monitor: CPU, GPU, SPD, IR, or ALL; "
            "default: CPU,GPU,SPD,IR"
        ),
    )
    parser.add_argument(
        "--simulate",
        type=parse_simulate,
        help="skip sysfs sensors and use values like CPU=80,GPU=70,SPD=55,IR=42",
    )
    parser.add_argument("--cpu-temp", help="explicit CPU temp*_input sysfs path")
    parser.add_argument("--gpu-temp", help="explicit GPU temp*_input sysfs path")
    parser.add_argument(
        "--spd-temp",
        action="append",
        help="explicit SPD temp*_input sysfs path; may be repeated or comma-separated",
    )
    parser.add_argument(
        "--spd-interval",
        type=float,
        default=DEFAULT_SPD_INTERVAL,
        help="minimum seconds between SPD temperature reads; default: 10",
    )
    parser.add_argument(
        "--gpu-temp-policy",
        choices=("active-only", "always"),
        default="active-only",
        help="read GPU temperature only when runtime_status is active, or always",
    )
    parser.add_argument("--ir-temp", help="explicit IR/surface temp*_input sysfs path")
    parser.add_argument(
        "--ir-interval",
        type=float,
        default=DEFAULT_IR_INTERVAL,
        help="minimum seconds between IR temperature reads; default: 5",
    )
    parser.add_argument("--hwmon", help="explicit hp hwmon directory")
    parser.add_argument(
        "--pwm",
        help="explicit pwm path, or a comma-separated list to drive every fan; "
        "default: every pwmN channel of the hp hwmon node",
    )
    parser.add_argument("--pwm-enable", help="explicit pwm1_enable path")
    parser.add_argument(
        "--fan-level-max",
        type=int,
        help="fan table level that maps to PWM 255; defaults to table maximum",
    )
    parser.add_argument(
        "--platform-profile",
        default="keep",
        help="optional platform_profile value to write, or keep",
    )
    parser.add_argument(
        "--no-restore-auto",
        action="store_true",
        help="do not return hp-wmi fan mode to automatic on exit",
    )
    parser.add_argument("--ignore-board", action="store_true")
    parser.add_argument("--log-every", type=int, default=10)
    parser.add_argument(
        "--log-keepalive",
        type=float,
        default=900.0,
        help=(
            "seconds of unchanged output after which one line is logged anyway, "
            "so a quiet loop stays distinguishable from a stalled one (0 disables)"
        ),
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser


def configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    configure_logging(args.verbose)

    curve = FanCurve.from_platform_json(args.config, args.profile)
    if args.dump_curve:
        dump_curve(curve)
        return 0

    check_board(args.ignore_board, args.dry_run)
    PlatformProfile(args.platform_profile, args.dry_run).apply()

    max_level = args.fan_level_max or curve.max_level
    reader = SensorReader.discover(
        args.sensors,
        args.cpu_temp,
        args.gpu_temp,
        args.spd_temp,
        args.ir_temp,
        gpu_temp_policy=args.gpu_temp_policy,
        spd_interval=args.spd_interval,
        simulate=args.simulate,
        ir_interval=args.ir_interval,
    )
    writer = FanWriter.discover(
        args.hwmon,
        args.pwm,
        args.pwm_enable,
        max_level=max_level,
        dry_run=args.dry_run,
        restore_auto=not args.no_restore_auto,
        decrease_delay=args.decrease_delay,
    )
    scheduler = Scheduler(
        curve,
        reader,
        writer,
        log_every=max(1, args.log_every),
        log_keepalive=args.log_keepalive,
    )

    stop = False

    def handle_signal(signum: int, _frame: object) -> None:
        nonlocal stop
        logging.info("received signal %s, stopping", signum)
        stop = True

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    try:
        scheduler.tick()
        while not args.once and not stop:
            time.sleep(args.interval)
            scheduler.tick()
    finally:
        writer.cleanup()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        raise SystemExit(1)
    except Exception as exc:
        logging.error("%s", exc)
        raise SystemExit(1)
