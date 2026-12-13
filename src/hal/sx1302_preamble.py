"""Meshtastic RX settings for the supported SX1302 HAL 2.1 ABI."""

import ctypes
import logging

logger = logging.getLogger(__name__)

# Semtech V2.1.0 loragw_reg.h: RX_TOP_LORA_SERVICE_FSK_TXRX_CFG6/7
# PREAMBLE_SYMB_NB. These are register-table IDs, not bus addresses.
SERVICE_PREAMBLE_LOW = 916
SERVICE_PREAMBLE_HIGH = 917
MESHTASTIC_PREAMBLE = 16


def configure_service_preamble(lib) -> None:
    """Override HAL startup defaults, including on installs retaining their HAL.

    Call after every lgw_start(), which resets these RX-only registers.
    Neither the multi-SF receive engines nor TX packet parameters are changed.
    """
    try:
        write = lib.lgw_reg_w
        read = lib.lgw_reg_r
    except AttributeError as exc:
        raise RuntimeError("HAL lacks service-modem preamble register access") from exc
    write.argtypes = [ctypes.c_uint16, ctypes.c_int32]
    write.restype = ctypes.c_int
    read.argtypes = [ctypes.c_uint16, ctypes.POINTER(ctypes.c_int32)]
    read.restype = ctypes.c_int
    for register, value in ((SERVICE_PREAMBLE_LOW, MESHTASTIC_PREAMBLE),
                            (SERVICE_PREAMBLE_HIGH, 0)):
        if write(register, value) != 0:
            raise RuntimeError("Cannot set LoRa service modem RX preamble")
    values = []
    for register in (SERVICE_PREAMBLE_LOW, SERVICE_PREAMBLE_HIGH):
        value = ctypes.c_int32()
        if read(register, ctypes.byref(value)) != 0:
            raise RuntimeError("Cannot read LoRa service modem RX preamble")
        values.append(value.value)
    if values != [MESHTASTIC_PREAMBLE, 0]:
        raise RuntimeError("LoRa service modem RX preamble verification failed")
    logger.info("LoRa service modem RX preamble verified: %d symbols", MESHTASTIC_PREAMBLE)


# Semtech V2.1.0 RX_TOP_TXRX_CFG6/7_PREAMBLE_SYMB_NB register IDs.
MULTI_SF_PREAMBLE_LOW = 553
MULTI_SF_PREAMBLE_HIGH = 554


def configure_multi_sf_preamble(lib) -> None:
    """Set the multi-SF RX preamble after each HAL start.

    The HAL default is 10; Meshtastic sends 16 symbols. SF7-SF12 were
    verified on hardware. This changes neither the SF mask nor TX settings.
    """
    try:
        write = lib.lgw_reg_w
        read = lib.lgw_reg_r
    except AttributeError as exc:
        raise RuntimeError("HAL lacks multi-SF preamble register access") from exc
    write.argtypes = [ctypes.c_uint16, ctypes.c_int32]
    write.restype = ctypes.c_int
    read.argtypes = [ctypes.c_uint16, ctypes.POINTER(ctypes.c_int32)]
    read.restype = ctypes.c_int
    for register, value in ((MULTI_SF_PREAMBLE_LOW, MESHTASTIC_PREAMBLE),
                            (MULTI_SF_PREAMBLE_HIGH, 0)):
        if write(register, value) != 0:
            raise RuntimeError("Cannot set multi-SF RX preamble")
    values = []
    for register in (MULTI_SF_PREAMBLE_LOW, MULTI_SF_PREAMBLE_HIGH):
        value = ctypes.c_int32()
        if read(register, ctypes.byref(value)) != 0:
            raise RuntimeError("Cannot read multi-SF RX preamble")
        values.append(value.value)
    if values != [MESHTASTIC_PREAMBLE, 0]:
        raise RuntimeError("Multi-SF RX preamble verification failed")
    logger.info("Multi-SF RX preamble verified: %d symbols", MESHTASTIC_PREAMBLE)
