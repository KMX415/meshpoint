"""Meshtastic Concentrator Gateway -- Edge Device Entry Point."""

from __future__ import annotations

import asyncio
import logging

from src.config import load_config, validate_activation
from src.coordinator import PipelineCoordinator
from src.log_format import print_banner, print_packet, setup_logging

setup_logging()
logger = logging.getLogger("concentrator")


def _add_serial_source(coordinator: PipelineCoordinator, config) -> None:
    try:
        from src.capture.serial_source import SerialCaptureSource
        from src.config import SerialDeviceConfig
    except ImportError:
        logger.warning(
            "Serial capture unavailable -- meshtastic package not installed"
        )
        return

    devices = config.capture.serial or [
        SerialDeviceConfig(
            serial_port=config.capture.serial_port,
            serial_baud=config.capture.serial_baud,
        )
    ]
    for dev in devices:
        if not (dev.serial_port or "").strip():
            logger.warning(
                "Skipping serial device with empty port (label=%r)",
                dev.label,
            )
            continue
        coordinator.capture_coordinator.add_source(
            SerialCaptureSource(
                port=dev.serial_port,
                baud=dev.serial_baud,
                label=dev.label,
            )
        )


def _add_concentrator_source(coordinator: PipelineCoordinator, config) -> None:
    try:
        from src.capture.concentrator_source import ConcentratorCaptureSource
        coordinator.capture_coordinator.add_source(
            ConcentratorCaptureSource(
                spi_path=config.capture.concentrator_spi_device,
                syncword=config.radio.sync_word,
                radio_config=config.radio,
                additional_receive=config.additional_receive,
                sx1261_spi_path=config.radio.sx1261_spi_path,
            )
        )
    except Exception:
        logger.exception("Concentrator source unavailable")


def _add_meshcore_usb_source(coordinator: PipelineCoordinator, config) -> None:
    try:
        from src.capture.meshcore_usb_detect import ports_used_by_other_services
        from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource
        usb_cfg = config.capture.meshcore_usb
        coordinator.capture_coordinator.add_source(
            MeshcoreUsbCaptureSource(
                serial_port=usb_cfg.serial_port,
                baud_rate=usb_cfg.baud_rate,
                auto_detect=usb_cfg.auto_detect,
                companion_boot_time=usb_cfg.companion_boot_time,
                serial_compatibility=usb_cfg.serial_compatibility,
                connection_type=usb_cfg.connection_type,
                tcp_host=usb_cfg.tcp_host,
                tcp_port=usb_cfg.tcp_port,
                exclude_ports=ports_used_by_other_services(config),
            )
        )
    except ImportError:
        logger.warning(
            "MeshCore USB unavailable -- meshcore package not installed"
        )


def _add_meshtasticd_source(coordinator: PipelineCoordinator, config) -> None:
    try:
        from src.capture.meshtasticd_bridge_source import MeshtasticdBridgeSource
        from src.capture.meshtasticd_config_sync import build_sync_settings_from_config

        md_cfg = config.capture.meshtasticd
        coordinator.capture_coordinator.add_source(
            MeshtasticdBridgeSource(
                host=md_cfg.host,
                port=md_cfg.port,
                default_frequency_mhz=config.radio.frequency_mhz or 906.875,
                sync_settings=build_sync_settings_from_config(config),
            )
        )
    except ImportError:
        logger.warning(
            "meshtasticd bridge unavailable -- meshtastic package not installed"
        )


async def run_standalone() -> None:
    """Run the pipeline without the web dashboard (CLI mode)."""
    config = load_config()
    validate_activation(config)
    coordinator = PipelineCoordinator(config)

    for source_name in config.capture.sources:
        if source_name == "serial":
            _add_serial_source(coordinator, config)
        elif source_name == "concentrator":
            _add_concentrator_source(coordinator, config)
        elif source_name == "meshcore_usb":
            _add_meshcore_usb_source(coordinator, config)
        elif source_name == "meshtasticd":
            _add_meshtasticd_source(coordinator, config)

    if (
        "meshcore_usb" not in config.capture.sources
        and config.capture.meshcore_usb.auto_detect
        and config.device.platform != "node"
    ):
        _add_meshcore_usb_source(coordinator, config)

    coordinator.on_packet(lambda pkt: print_packet(pkt))
    await coordinator.start()
    print_banner(config)
    logger.info("Standalone mode -- listening for packets")

    try:
        while True:
            await asyncio.sleep(1)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await coordinator.stop()


if __name__ == "__main__":
    asyncio.run(run_standalone())
