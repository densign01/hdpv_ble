"""Hunter Douglas PowerView BLE API."""

import asyncio
from dataclasses import dataclass
from enum import Enum
import time
from typing import Final

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak.uuids import normalize_uuid_str
from bleak_retry_connector import establish_connection
from cryptography.hazmat.primitives.ciphers import (
    Cipher,
    CipherContext,
    algorithms,
    modes,
)

from homeassistant.components.cover import (
    ATTR_CURRENT_POSITION,
    ATTR_CURRENT_TILT_POSITION,
)

from .const import LOGGER, TIMEOUT

UUID_COV_SERVICE: Final[str] = normalize_uuid_str("fdc1")
UUID_TX: Final[str] = "cafe1001-c0ff-ee01-8000-a110ca7ab1e0"
UUID_DEV_SERVICE: Final[str] = normalize_uuid_str("180a")
UUID_BAT_SERVICE: Final[str] = normalize_uuid_str("180f")

ATTR_ACTIVITY: Final[str] = "activity"


SHADE_TYPE: Final[dict[int, str]] = {
    # up down only
    1: "Designer Roller",
    4: "Roman",
    5: "Bottom Up",
    6: "Duette",
    10: "Duette and Applause SkyLift",
    19: "Provenance Woven Wood",
    31: "Vignette",
    32: "Vignette",
    42: "M25T Roller Blind",
    49: "AC Roller",
    52: "Banded Shades",
    53: "Sonnette",
    84: "Vignette",
    # top down bottom up
    8: "Duette, Top Down Bottom Up",
    9: "Duette DuoLite, Top Down Bottom Up",
    33: "Duette Architella, Top Down Bottom Up",
    39: "Parkland",
    47: "Pleated, Top Down Bottom Up",
    # top down, tilt anywhere
    51: "Venetian, Tilt Anywhere",
    62: "Venetian, Tilt Anywhere",
}

OPEN_POSITION: Final[int] = 100
CLOSED_POSITION: Final[int] = 0

POWER_LEVELS: Final[dict[int, int]] = {
    4: 100,  # 4 is hardwired
    3: 100,  # 3 = 100% to 51% power remaining
    2: 50,  # 2 = 50% to 21% power remaining
    1: 20,  # 1 = 20% or less power remaining
    0: 0,  # 0 = No power remaining
}


class PowerViewCommandError(Exception):
    """The shade rejected a command or sent an unexpected response."""


class ShadeCmd(Enum):
    """The PowerView cover commands."""

    SET_POSITION = 0x01F7
    STOP = 0xB8F7
    ACTIVATE_SCENE = 0xBAF7
    IDENTIFY = 0x11F7


@dataclass
class PVDeviceInfo:
    """Dataclass holding available PowerView device information."""

    manufacturer: str = ""
    model: str = ""
    serial_nr: str = ""
    hw_rev: str = ""
    fw_rev: str = ""
    sw_rev: str = ""
    battery_level: int = 0


class PowerViewBLE:
    """Class to handle connection to PowerView remote device."""

    def __init__(self, ble_device: BLEDevice, home_key: bytes = b"") -> None:
        """Initialize device API via Bluetooth."""
        self._ble_device: Final[BLEDevice] = ble_device
        self.name: Final[str] = self._ble_device.name or "unknown"
        self._seqcnt: int = 1
        self._client: BleakClient = BleakClient(
            self._ble_device,
            disconnected_callback=self._on_disconnect,
            services=[
                UUID_COV_SERVICE,
                UUID_DEV_SERVICE,
                # self.UUID_BAT_SERVICE,
            ],
        )
        self._data_event = asyncio.Event()
        self._data: bytes = b""
        self._info: PVDeviceInfo = PVDeviceInfo()
        self._is_encrypted: bool = False
        self._cmd_lock: Final = asyncio.Lock()
        self._cmd_next: tuple[ShadeCmd, bytes]
        self._cmd_gen: int = 0
        # Shared by callers whose command was queued behind the one in
        # flight; resolved with the outcome of the drained run.
        self._cmd_waiters: asyncio.Future[None] | None = None
        self._cipher: Final[Cipher | None] = (
            Cipher(algorithms.AES(home_key), modes.CTR(bytes(16)))
            if len(home_key) == 16
            else None
        )

    async def _wait_event(self) -> None:
        await self._data_event.wait()
        self._data_event.clear()

    @property
    def encrypted(self) -> bool:
        """Return whether communication with this shade is encrypted."""
        return self._is_encrypted

    @encrypted.setter
    def encrypted(self, value: bool) -> None:
        self._is_encrypted = value

    @property
    def has_key(self) -> bool:
        """Return whether a valid 16-byte home key is configured."""
        return self._cipher is not None

    @property
    def info(self) -> PVDeviceInfo:
        """Return device information, e.g. SW version."""
        return self._info

    @property
    def is_connected(self) -> bool:
        """Return whether remote device is connected."""
        return self._client.is_connected

    # general cmd: uint16_t cmd, uint8_t seqID, uint8_t data_len
    async def _cmd(self, cmd: tuple[ShadeCmd, bytes], disconnect: bool = True) -> None:
        """Send one BLE command, draining any commands queued while we send.

        If another _cmd call lands while we hold the connection (typical for
        HomeKit users tapping close while a shade is still opening), it
        updates self._cmd_next and waits. We then keep the same BLE
        session open and immediately run that newer command too, so user
        intent is honoured without waiting for the in-flight BLE write
        to complete or a subsequent press to re-fire. Queued callers get
        the outcome of that run, so a failure is never reported as success.
        """
        self._cmd_gen += 1
        self._cmd_next = cmd
        if self._cmd_lock.locked():
            LOGGER.debug("%s: device busy, queueing %s", self.name, cmd[0])
            if self._cmd_waiters is None:
                self._cmd_waiters = asyncio.get_running_loop().create_future()
            await asyncio.shield(self._cmd_waiters)
            return

        async with self._cmd_lock:
            error: BaseException | None = None
            completed: bool = False
            try:
                await self._drain_cmd(disconnect)
                completed = True
            except BaseException as ex:
                if isinstance(ex, Exception):
                    LOGGER.error("Error: %s - %s", type(ex).__name__, ex)
                error = ex
                raise
            finally:
                if (waiters := self._cmd_waiters) is not None:
                    self._cmd_waiters = None
                    if not completed:
                        waiter_err: Exception = (
                            error
                            if isinstance(error, Exception)
                            else PowerViewCommandError(
                                f"{self.name}: in-flight command was cancelled"
                            )
                        )
                        waiters.set_exception(waiter_err)
                        # waiters may all have been cancelled
                        waiters.exception()
                    else:
                        waiters.set_result(None)

    async def _drain_cmd(self, disconnect: bool) -> None:
        """Connect, drain queued commands, disconnect, and reconnect if one arrived during disconnect."""
        while True:
            cmd_run: tuple[ShadeCmd, bytes] | None = None
            failed: bool = False
            try:
                await self._connect()
                while True:
                    cmd_run = self._cmd_next
                    await self._send(cmd_run)
                    # If nothing new was queued during this send, we're done.
                    if self._cmd_next is cmd_run:
                        break
                    LOGGER.debug(
                        "%s: draining queued %s on the same connection",
                        self.name,
                        self._cmd_next[0],
                    )
            except BaseException:
                failed = True
                raise
            finally:
                if disconnect or failed:
                    await self.disconnect()
            # A command queued while we were disconnecting was not sent
            # yet: reconnect and send it before releasing the lock.
            if self._cmd_next is cmd_run:
                return

    async def _send(self, cmd: tuple[ShadeCmd, bytes]) -> None:
        """Send one frame on the open connection and verify the response."""
        seq_nr: int = self._seqcnt
        # sequence id is a single byte; wrap 255 -> 1 (0 unused)
        self._seqcnt = self._seqcnt % 0xFF + 1
        tx_data: bytes = bytes(
            int.to_bytes(cmd[0].value, 2, byteorder="little")
            + bytes([seq_nr, len(cmd[1])])
            + cmd[1]
        )
        # Only the plaintext is logged: plaintext and ciphertext
        # together reveal the (fixed) AES-CTR keystream.
        LOGGER.debug("sending cmd: %s", tx_data.hex(" "))
        if self._cipher is not None and self._is_encrypted:
            enc: CipherContext = self._cipher.encryptor()
            tx_data = enc.update(tx_data) + enc.finalize()
        elif self._is_encrypted:
            LOGGER.warning(
                "%s is paired to a PowerView home but no home key is "
                "set; sending unencrypted, the shade may ignore it",
                self.name,
            )
        self._data_event.clear()
        await self._client.write_gatt_char(UUID_TX, tx_data, False)
        LOGGER.debug("waiting for response")
        try:
            await asyncio.wait_for(self._wait_event(), timeout=TIMEOUT)
        except TimeoutError as ex:
            # Don't keep retrying queued commands after a timeout
            # — surface the error to the caller.
            raise TimeoutError("Device did not send confirmation.") from ex
        self._verify_response(self._data, seq_nr, cmd[0])

    @staticmethod
    def dec_manufacturer_data(data: bytearray) -> list[tuple[str, float]]:
        """Decode manufacturer data from BLE advertisement V2."""
        if len(data) != 9:
            LOGGER.debug("not a V2 record!")
            return []
        pos: Final[int] = int.from_bytes(data[3:5], byteorder="little")
        pos2: Final[int] = (int(data[5]) << 4) + (int(data[4]) >> 4)
        return [
            (ATTR_CURRENT_POSITION, ((pos >> 2) / 10)),
            ("position2", pos2 >> 2),
            ("position3", int(data[6])),
            (ATTR_CURRENT_TILT_POSITION, int(data[7])),
            ("home_id", int.from_bytes(data[0:2], byteorder="little")),
            ("type_id", int(data[2])),
            ("is_opening", bool(pos & 0x3 == 0x2)),
            ("is_closing", bool(pos & 0x3 == 0x1)),
            ("battery_charging", bool(pos & 0x3 == 0x3)),  # observed
            ("battery_level", POWER_LEVELS[(data[8] >> 6)]),  # cannot hit 4
            ("resetMode", bool(data[8] & 0x1)),
            ("resetClock", bool(data[8] & 0x2)),
            # Bit 0x04 observed correlated with shades that ACK BLE
            # commands with error_code=0 but refuse to physically move.
            # Empirically:
            #   * set on idle / parked shades
            #   * transiently clears for ~10s while the motor is
            #     actively tracking position (e.g. during a remote-
            #     triggered move)
            #   * snaps back on as soon as the motor settles
            # Best read as a "motor is in low-power / sleep" flag. When
            # set, SET_POSITION frames are ACK'd with error_code=0 but
            # the motor ignores them — the integration sends a wake-up
            # frame first (see api.set_position wake_first kwarg).
            ("low_power_mode", bool(data[8] & 0x4)),
        ]

    # position cmd: uint16_t pos1, uint16_t pos2, uint16_t pos3, uint16_t tilt, uint8_t velocity
    async def set_position(
        self,
        pos1: int,
        pos2: int = 0x8000,
        pos3: int = 0x8000,
        tilt: int = 0x8000,
        velocity: int = 0x0,
        disconnect: bool = True,
        wake_first: bool = False,
    ) -> None:
        """Set position of device.

        wake_first: send the SET_POSITION frame twice with a 0.5s gap. Shades
        in low-power state (low_power_mode bit set in their advert) ACK
        the first frame with error_code=0 but ignore it physically; the
        second frame, sent while the motor is briefly awake, actually moves
        the shade. Pass `wake_first=True` whenever the cover entity has
        observed `low_power_mode=on` for this shade.
        """
        LOGGER.debug(
            "%s setting position to %i/%i/%i, tilt %i, velocity %s%s",
            self.name,
            pos1,
            pos2,
            pos3,
            tilt,
            velocity,
            " (wake_first)" if wake_first else "",
        )
        payload = (
            ShadeCmd.SET_POSITION,
            int.to_bytes(pos1 * 100, 2, byteorder="little")
            + int.to_bytes(pos2, 2, byteorder="little")
            + int.to_bytes(pos3, 2, byteorder="little")
            + int.to_bytes(tilt, 2, byteorder="little")
            + int.to_bytes(velocity, 1),
        )
        if wake_first:
            # First send wakes the motor but is ignored. Keep the connection
            # open so the second send hits the same BLE session.
            try:
                await self._cmd(payload, disconnect=False)
            except (BleakError, TimeoutError) as ex:
                LOGGER.debug("%s wake-up send failed (ignored): %s", self.name, ex)
            wake_gen = self._cmd_gen
            await asyncio.sleep(0.5)
            if self._cmd_gen != wake_gen:
                LOGGER.debug(
                    "%s: skipping wake-up resend; superseded by a newer command",
                    self.name,
                )
                return
        await self._cmd(payload, disconnect)

    async def open(self, wake_first: bool = False) -> None:
        """Fully open cover."""
        LOGGER.debug("%s open", self.name)
        await self.set_position(OPEN_POSITION, wake_first=wake_first)

    async def stop(self) -> None:
        """Stop device movement."""
        LOGGER.debug("%s stop", self.name)
        await self._cmd((ShadeCmd.STOP, b""))

    async def close(self, wake_first: bool = False) -> None:
        """Fully close cover."""
        LOGGER.debug("%s close", self.name)
        await self.set_position(CLOSED_POSITION, wake_first=wake_first)

    # uint8_t scene#, uint8_t unknown
    # open: scene 2
    # close: scene 3
    async def activate_scene(self, idx: int) -> None:
        """Activate stored scene."""
        LOGGER.debug("%s set scene #%i", self.name, idx)
        await self._cmd(
            (
                ShadeCmd.ACTIVATE_SCENE,
                int.to_bytes(idx, 1, byteorder="little") + bytes([0xA2]),
            ),
        )

    async def identify(self, beeps: int = 0x3) -> None:
        """Identify device."""
        LOGGER.debug("%s identify (%i)", self.name, beeps)
        await self._cmd((ShadeCmd.IDENTIFY, bytes([min(beeps, 0xFF)])))

    def _verify_response(self, data: bytes, seq_nr: int, cmd: ShadeCmd) -> None:
        """Verify shade response data, raise PowerViewCommandError if invalid."""
        if len(data) < 5:
            raise PowerViewCommandError(f"{self.name}: response message too short")
        if int.from_bytes(data[0:2], byteorder="little") != cmd.value & 0xFFEF:
            raise PowerViewCommandError(
                f"{self.name}: response to wrong command"
                + (", check the home key" if self._is_encrypted else "")
            )
        if int(data[2]) != seq_nr:
            raise PowerViewCommandError(
                f"{self.name}: response sequence id {int(data[2])} wrong, "
                f"expected {seq_nr}"
            )
        if int(data[3]) != 1:
            raise PowerViewCommandError(f"{self.name}: wrong response data length")
        if int(data[4]) != 0:
            raise PowerViewCommandError(
                f"{self.name}: command {cmd.value:X} returned error #{int(data[4])}"
            )

    async def query_dev_info(self) -> dict[str, str]:
        """Return detailed device information."""
        data: dict[str, str] = {}
        uuids: Final[dict[str, str]] = {
            "manufacturer": "2a29",
            "model": "2a24",
            "serial_nr": "2a25",
            "hw_rev": "2a27",
            "fw_rev": "2a26",
            "sw_rev": "2a28",
        }

        async with self._cmd_lock:
            try:
                await self._connect()

                for key, uuid in uuids.items():
                    LOGGER.debug("querying %s(%s)", key, uuid)
                    data[key] = (
                        (await self._client.read_gatt_char(normalize_uuid_str(uuid)))
                        .copy()
                        .decode("UTF-8", errors="replace")
                    )
            except (BleakError, TimeoutError) as ex:
                LOGGER.debug("%s: querying failed: %s", self.name, ex)
                raise
            finally:
                await self.disconnect()
        LOGGER.debug("%s device data: %s", self.name, data)
        return data.copy()

    def _on_disconnect(self, client: BleakClient) -> None:
        """Disconnect callback function."""

        LOGGER.debug("Disconnected from %s", client.address)

    def _notification_handler(self, _sender, data: bytearray) -> None:
        self._data = bytes(data)
        if self._cipher is not None and self._is_encrypted:
            dec: CipherContext = self._cipher.decryptor()
            self._data = bytes(dec.update(bytes(data)) + dec.finalize())
        # Only the plaintext is logged, see _cmd().
        LOGGER.debug("%s received BLE data: %s", self.name, self._data.hex(" "))

        self._data_event.set()

    async def _connect(self) -> None:
        """Connect to the device and setup notification if not connected."""

        LOGGER.debug("Connecting %s", self.name)

        if self.is_connected:
            LOGGER.debug("%s already connected", self.name)
            return

        start: float = time.time()
        self._client = await establish_connection(
            BleakClient,
            self._ble_device,
            self.name,
            disconnected_callback=self._on_disconnect,
            services=[
                UUID_COV_SERVICE,
                UUID_DEV_SERVICE,
                # self.UUID_BAT_SERVICE,
            ],
        )
        await self._client.start_notify(UUID_TX, self._notification_handler)

        LOGGER.debug("\tconnect took %is", time.time() - start)

        # await self._query_dev_info()

    async def disconnect(self) -> None:
        """Disconnect the device and stop notifications."""

        if self.is_connected:
            LOGGER.debug("Disconnecting device %s", self.name)
            try:
                self._data_event.clear()
                await self._client.disconnect()
            except BleakError:
                LOGGER.warning("Disconnect failed!")
