def gpon_to_ifindex(shelf: int, slot: int, port: int) -> int:
    return (0x11 << 24) | (shelf << 16) | (slot << 8) | port

def ifindex_to_gpon(ifindex: int) -> tuple[int, int, int, int]:
    # Возвращает (type, shelf, slot, port); для gpon_olt type == 17 (0x11)
    return (
        (ifindex >> 24) & 0xFF,
        (ifindex >> 16) & 0xFF,
        (ifindex >> 8) & 0xFF,
        ifindex & 0xFF,
    )

# Пример:
# gpon_to_ifindex(1, 1, 5) -> 285278469
# ifindex_to_gpon(285278731) -> (17, 1, 2, 11) -> gpon_olt-1/2/11

