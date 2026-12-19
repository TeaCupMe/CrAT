"""Opt-in virtual timing. Never advertise these simulated capabilities to a physical bench."""

from fractions import Fraction

from crat_contracts.measurements import MeasurementSource, Quality
from crat_scenario.virtual_timing import DEFAULT_RATE as DEFAULT_RATE
from crat_scenario.virtual_timing import (
    MAX_CHANNELS,
    MAX_RATE,
    MAX_RECORDS,
    NS,
)
from crat_scenario.virtual_timing import timed_bindings as timed_bindings

from .instruments import DriverError, Samples
from .simulation import VirtualDut
from .virtual import EdgeCapture, VirtualGpio


def _ceil(value: int, unit: int) -> int:
    return (value + unit - 1) // unit


class SampleWindow:
    def __init__(self, driver: "TimedGpio", channels: tuple[str, ...], rate: int, duration: int):
        self.driver = driver
        self.rate = rate
        self.duration = duration
        self.captures: list[EdgeCapture] = []
        try:
            for channel in channels:
                self.captures.append(driver.capture(channel))
        except Exception:
            self.cancel()
            raise

    def cancel(self) -> None:
        for capture in self.captures:
            capture.cancel()

    def stop(self) -> Samples:
        try:
            traces = [capture.stop() for capture in self.captures]
        finally:
            self.cancel()
        start, end = traces[0].start_ns, traces[0].end_ns
        count = _ceil((end - start) * self.rate, NS)
        if count == 0:
            raise ValueError("Пустое окно синхронного захвата")
        if count > self.driver.remaining_samples or end - start > self.duration:
            raise TimeoutError("Исчерпан лимит виртуальной записи")
        self.driver.remaining_samples -= count
        data = bytearray(count)
        for bit, trace in enumerate(traces):
            # One common [start, end) clock. Changes at the sampling instant are visible.
            level, cursor = trace.initial, 0
            for edge in trace.edges:
                boundary = _ceil((edge.at_ns - start) * self.rate, NS)
                if level:
                    for index in range(cursor, boundary):
                        data[index] |= 1 << bit
                level, cursor = edge.level, boundary
            if level:
                for index in range(cursor, count):
                    data[index] |= 1 << bit
        return Samples(
            source=MeasurementSource(instrument=self.driver.info.instrument),
            clock_id=self.driver.clock.clock_id,
            start_ns=start,
            end_ns=end,
            quality=Quality(
                complete=all(t.quality.complete for t in traces),
                lost_events=sum(t.quality.lost_events or 0 for t in traces),
                buffer_overflow=any(t.quality.buffer_overflow for t in traces),
                timing_uncertainty_ns=0,
            ),
            channels=tuple(self.driver.observed_pin(c.channel) for c in self.captures),
            sample_rate_hz=self.rate,
            sample_count=count,
            data=bytes(data),
        )


class Wave:
    def __init__(
        self, driver: "TimedGpio", channel: str, frequency: int, duty: float, tolerance: int
    ):
        self.driver = driver
        self.channel = channel
        self.start = driver.clock.now_ns
        self.period = Fraction(NS, frequency)
        self.high = self.period * Fraction(str(duty)) / 100
        if self.high not in (0, self.period):
            if min(self.high, self.period - self.high) < 1:
                raise ValueError("Импульс короче 1 нс")
            if tolerance == 0 and (self.period.denominator != 1 or self.high.denominator != 1):
                raise ValueError("Недостижимый допуск ШИМ")
        self.tick = 0
        self.live = True
        self.transition()

    def transition(self) -> None:
        if not self.live:
            return
        if not self.driver.remaining_edges:
            raise TimeoutError("Исчерпан лимит фронтов генератора")
        self.driver.remaining_edges -= 1
        self.driver.write(self.channel, self.tick % 2 == 0 and self.high > 0, timed=True)
        if self.high in (0, self.period):
            return
        # Compute from the original epoch. Never accumulate per-period rounding.
        self.tick += 1
        offset = self.period * (self.tick // 2) + (self.high if self.tick % 2 else 0)
        self.driver.clock.schedule(self.start + round(offset), self.transition, external=True)

    def cancel(self) -> None:
        if self.live:
            self.live = False
            self.driver.waves.pop(self.channel, None)
            if self.driver.discover():
                self.driver.release(self.channel)

    def stop(self) -> None:
        self.driver.check_operation("pwm.stop")
        self.cancel()


class TimedGpio(VirtualGpio):
    def __init__(
        self,
        dut: VirtualDut,
        name: str,
        capabilities: frozenset[str],
        observe: dict[str, str],
        drive: dict[str, str],
    ):
        super().__init__(dut, name, capabilities, observe, drive)
        self.remaining_edges = MAX_RECORDS
        self.remaining_samples = MAX_RECORDS
        self.waves: dict[str, Wave] = {}

    def observed_pin(self, channel: str) -> str:
        return self._pin(channel, "edge_detection")

    def pulse(self, channel: str, *, duration_ns: int, tolerance_ns: int) -> None:
        self.check_operation("pulse")
        if channel in self.waves:
            raise DriverError(self.info.instrument, "pulse", "busy")
        self.write(channel, True, timed=True)
        try:
            self.clock.wait_until(self.clock.now_ns + duration_ns)
        finally:
            self.write(channel, False, timed=True)

    def pwm(
        self, channel: str, *, frequency_hz: int, duty_percent: float, tolerance_ns: int
    ) -> Wave:
        self.check_operation("pwm.start")
        if channel in self.waves:
            raise DriverError(self.info.instrument, "pwm.start", "busy")
        wave = Wave(self, channel, frequency_hz, duty_percent, tolerance_ns)
        self.waves[channel] = wave
        return wave

    def sample(
        self,
        channels: tuple[str, ...],
        *,
        rate_hz: int,
        max_channel_skew_ns: int | None,
        duration_ns: int,
    ) -> SampleWindow:
        self.check_operation("sample")
        if not 1 <= len(channels) <= MAX_CHANNELS or not 1 <= rate_hz <= MAX_RATE:
            raise ValueError("Предел виртуальной записи")
        return SampleWindow(self, channels, rate_hz, duration_ns)

    def cancel(self) -> None:
        for wave in tuple(self.waves.values()):
            wave.cancel()
        super().cancel()
