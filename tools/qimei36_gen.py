"""离线生成 QIMEI36（不依赖官方客户端、不依赖第三方库）。

只依赖 Python 标准库。

用法：
  python3 tools/qimei36_gen.py                 # 随机一台设备，打印一枚 qimei36
  python3 tools/qimei36_gen.py --mac 020000abcdef
  python3 tools/qimei36_gen.py -n 5            # 连取 5 枚
每次申请都会把「设备画像 → qimei36」追加到本目录的 q36_log.tsv。

与 tools/qimei36_fetch.py 的区别：那个是从本机官方客户端里**扫**出真值，
这个是在没有客户端的环境里**申请**一枚新值；两者都写进 config.json 的
marvis_qimei36 才有意义（用 tools/admin.py 或直接改配置）。
"""
import base64
import hashlib
import json
import os
import random
import re
import struct
import time
import urllib.request

# ---------------------------------------------------------------- AES-128
_SBOX = [
    0x63,0x7c,0x77,0x7b,0xf2,0x6b,0x6f,0xc5,0x30,0x01,0x67,0x2b,0xfe,0xd7,0xab,0x76,
    0xca,0x82,0xc9,0x7d,0xfa,0x59,0x47,0xf0,0xad,0xd4,0xa2,0xaf,0x9c,0xa4,0x72,0xc0,
    0xb7,0xfd,0x93,0x26,0x36,0x3f,0xf7,0xcc,0x34,0xa5,0xe5,0xf1,0x71,0xd8,0x31,0x15,
    0x04,0xc7,0x23,0xc3,0x18,0x96,0x05,0x9a,0x07,0x12,0x80,0xe2,0xeb,0x27,0xb2,0x75,
    0x09,0x83,0x2c,0x1a,0x1b,0x6e,0x5a,0xa0,0x52,0x3b,0xd6,0xb3,0x29,0xe3,0x2f,0x84,
    0x53,0xd1,0x00,0xed,0x20,0xfc,0xb1,0x5b,0x6a,0xcb,0xbe,0x39,0x4a,0x4c,0x58,0xcf,
    0xd0,0xef,0xaa,0xfb,0x43,0x4d,0x33,0x85,0x45,0xf9,0x02,0x7f,0x50,0x3c,0x9f,0xa8,
    0x51,0xa3,0x40,0x8f,0x92,0x9d,0x38,0xf5,0xbc,0xb6,0xda,0x21,0x10,0xff,0xf3,0xd2,
    0xcd,0x0c,0x13,0xec,0x5f,0x97,0x44,0x17,0xc4,0xa7,0x7e,0x3d,0x64,0x5d,0x19,0x73,
    0x60,0x81,0x4f,0xdc,0x22,0x2a,0x90,0x88,0x46,0xee,0xb8,0x14,0xde,0x5e,0x0b,0xdb,
    0xe0,0x32,0x3a,0x0a,0x49,0x06,0x24,0x5c,0xc2,0xd3,0xac,0x62,0x91,0x95,0xe4,0x79,
    0xe7,0xc8,0x37,0x6d,0x8d,0xd5,0x4e,0xa9,0x6c,0x56,0xf4,0xea,0x65,0x7a,0xae,0x08,
    0xba,0x78,0x25,0x2e,0x1c,0xa6,0xb4,0xc6,0xe8,0xdd,0x74,0x1f,0x4b,0xbd,0x8b,0x8a,
    0x70,0x3e,0xb5,0x66,0x48,0x03,0xf6,0x0e,0x61,0x35,0x57,0xb9,0x86,0xc1,0x1d,0x9e,
    0xe1,0xf8,0x98,0x11,0x69,0xd9,0x8e,0x94,0x9b,0x1e,0x87,0xe9,0xce,0x55,0x28,0xdf,
    0x8c,0xa1,0x89,0x0d,0xbf,0xe6,0x42,0x68,0x41,0x99,0x2d,0x0f,0xb0,0x54,0xbb,0x16,
]
_RCON = [0x01,0x02,0x04,0x08,0x10,0x20,0x40,0x80,0x1b,0x36]


def _xtime(a):
    return ((a << 1) ^ 0x1b) & 0xff if a & 0x80 else a << 1


def _mul(a, b):
    r = 0
    while b:
        if b & 1:
            r ^= a
        a = _xtime(a)
        b >>= 1
    return r


def _expand(key):
    nk = len(key) // 4
    nr = nk + 6
    w = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    for i in range(nk, 4 * (nr + 1)):
        t = list(w[i - 1])
        if i % nk == 0:
            t = t[1:] + t[:1]
            t = [_SBOX[b] for b in t]
            t[0] ^= _RCON[i // nk - 1]
        elif nk > 6 and i % nk == 4:
            t = [_SBOX[b] for b in t]
        w.append([w[i - nk][j] ^ t[j] for j in range(4)])
    return [bytes(b for word in w[4 * r:4 * r + 4] for b in word) for r in range(nr + 1)]


def _enc_block(block, rk):
    nr = len(rk) - 1
    s = [b ^ k for b, k in zip(block, rk[0])]
    for rnd in range(1, nr + 1):
        # SubBytes + ShiftRows
        s = [_SBOX[s[(r + 4 * ((c + r) % 4))]] for c in range(4) for r in range(4)]
        if rnd != nr:
            t = []
            for c in range(4):
                a = s[4 * c:4 * c + 4]
                t += [_mul(a[0], 2) ^ _mul(a[1], 3) ^ a[2] ^ a[3],
                      a[0] ^ _mul(a[1], 2) ^ _mul(a[2], 3) ^ a[3],
                      a[0] ^ a[1] ^ _mul(a[2], 2) ^ _mul(a[3], 3),
                      _mul(a[0], 3) ^ a[1] ^ a[2] ^ _mul(a[3], 2)]
            s = t
        s = [b ^ k for b, k in zip(s, rk[rnd])]
    return bytes(s)


def aes_cbc_enc(data, key, iv):
    rk = _expand(key)
    out, prev = b"", iv
    for i in range(0, len(data), 16):
        blk = bytes(a ^ b for a, b in zip(data[i:i + 16], prev))
        prev = _enc_block(blk, rk)
        out += prev
    return out


# ------------------------------------------------------------- ChaCha20
def _qr(s, a, b, c, d):
    def rot(v, n):
        return ((v << n) | (v >> (32 - n))) & 0xffffffff
    s[a] = (s[a] + s[b]) & 0xffffffff; s[d] ^= s[a]; s[d] = rot(s[d], 16)
    s[c] = (s[c] + s[d]) & 0xffffffff; s[b] ^= s[c]; s[b] = rot(s[b], 12)
    s[a] = (s[a] + s[b]) & 0xffffffff; s[d] ^= s[a]; s[d] = rot(s[d], 8)
    s[c] = (s[c] + s[d]) & 0xffffffff; s[b] ^= s[c]; s[b] = rot(s[b], 7)


def chacha20_block(key, counter, nonce):
    st = [0x61707865, 0x3320646e, 0x79622d32, 0x6b206574]
    st += list(struct.unpack("<8I", key))
    st += [counter & 0xffffffff, (counter >> 32) & 0xffffffff]
    st += list(struct.unpack("<2I", nonce))
    w = list(st)
    for _ in range(10):
        _qr(w, 0, 4, 8, 12); _qr(w, 1, 5, 9, 13); _qr(w, 2, 6, 10, 14); _qr(w, 3, 7, 11, 15)
        _qr(w, 0, 5, 10, 15); _qr(w, 1, 6, 11, 12); _qr(w, 2, 7, 8, 13); _qr(w, 3, 4, 9, 14)
    return struct.pack("<16I", *[(w[i] + st[i]) & 0xffffffff for i in range(16)])


def chacha20_xor(data, key, nonce16):
    """nonce16: 16 字节 OpenSSL 风格 IV = counter(LE32) + nonce(12)。"""
    counter = int.from_bytes(nonce16[:8], "little")
    nonce = nonce16[8:16]
    out, pos = b"", 0
    while pos < len(data):
        ks = chacha20_block(key, counter, nonce)
        out += bytes(a ^ b for a, b in zip(data[pos:pos + 64], ks))
        counter += 1
        pos += 64
    return out


# ------------------------------------------------------------- protobuf
def _varint(v):
    out = bytearray()
    while True:
        b = v & 0x7f
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _tag(field, wire):
    return _varint((field << 3) | wire)


def pb_str(field, value):
    b = value.encode() if isinstance(value, str) else value
    return _tag(field, 2) + _varint(len(b)) + b


def pb_int(field, value):
    return _tag(field, 0) + _varint(value)


# ------------------------------------------------------------- 签名
_SN_HEAD = bytes.fromhex("4c438510")
_CHACHA_NONCE = bytes(8) + bytes.fromhex("a3a244ef7fe5a465")
_V0_PREFIX = bytes.fromhex("B435B4069B69AD11ED309651F7DBFA2D")
_TAIL = bytes.fromhex("78563412")


def sign(material: bytes, frac_us: int) -> bytes:
    first = hashlib.md5(material).digest()
    key = frac_us.to_bytes(4, "little") + bytes(28)
    transformed = chacha20_xor(first, key, _CHACHA_NONCE)
    dk = bytes([0x28, transformed[5], 0x47, 0x2b, first[4], 0x2c, 0x4c, 0x4b])
    second = hashlib.md5(_V0_PREFIX + dk).digest()
    mask = first[:4] + bytes([(frac_us >> 24) & 0xff, 0, 0, 0]) + transformed[1:5] + _TAIL
    obf = bytes(mask[i] ^ second[i] ^ dk[i & 7] for i in range(16))
    return (_SN_HEAD + bytes([first[4], transformed[5]]) + frac_us.to_bytes(4, "big")
            + obf + bytes(8))


# ------------------------------------------------------------- 报文
# 2048 位 RSA 公钥（从协议文档的 PEM 解析得到：模数 n、指数 e）
RSA_N = 20790443807141217186691056349265923642428358505240811834260110212268846281329387414748619399956919361719712237019637932253884395478973720830837717900721121211325914806131592686309598378232006870145633306651116001969035443685846029829690409801716468885456837262836362069145696912458288060262487452979734999259798153414381744631734413812242852054001558510338067811051584024889282202961593196989084508805449869354767990682978707357573655590101504188379755835950966741058511298403123253534850768295292603851995240703485195094958095607813445504077156009304996982812540340726123987814256791265639030093104263946477727501907
RSA_E = 65537

INNER_KEY = bytes.fromhex("FF802003F67F55BE8B535A97B01B459D")
INNER_IV = bytes.fromhex("B8221969C27A8019D533B139ADE71BCC")


# 设备画像池。MAC 前缀与网卡名成对出现，避免「Intel 的 MAC 配 Realtek 的网卡名」
# 这种自相矛盾的组合；OUI 都是真实厂商段，不再用 02:00:00 那种一眼假的本地管理地址。
_NICS = (
    ("3c7c3f", "Intel(R) Ethernet Connection (7) I219-V"),
    ("8c1645", "Intel(R) I211 Gigabit Network Connection"),
    ("a4bb6d", "Intel(R) Ethernet Connection (12) I219-V"),
    ("94652d", "Intel(R) Ethernet Connection I219-LM"),
    ("6805ca", "Intel(R) Ethernet Connection (2) I219-V"),
    ("00e04c", "Realtek PCIe GbE Family Controller"),
    ("001d0f", "Realtek PCIe GbE Family Controller"),
    ("04d4c4", "Realtek PCIe GbE Family Controller"),
    ("2c56dc", "Intel(R) I211 Gigabit Network Connection"),
    ("1c1b0d", "Realtek PCIe GbE Family Controller"),
    ("b42e99", "Intel(R) Ethernet Connection (2) I219-V"),
    ("4ccc6a", "Realtek PCIe GbE Family Controller"),
    ("18dbf2", "Intel(R) Ethernet Connection (7) I219-LM"),
    ("b083fe", "Intel(R) Ethernet Connection (11) I219-LM"),
    ("3cd92b", "Realtek PCIe GbE Family Controller"),
)

# 9 代 Coffee Lake Refresh：这几个型号的 CPUID 都是 000906ED，
# 所以换型号名不需要动 CPUID，也就不会出现「型号与 CPUID 对不上」的新破绽。
_CPUID = "BFEBFBFF000906ED"
_CPUS = (
    "Intel(R) Core(TM) i7-9700 CPU @ 3.00GHz",
    "Intel(R) Core(TM) i7-9700F CPU @ 3.00GHz",
    "Intel(R) Core(TM) i7-9700K CPU @ 3.60GHz",
    "Intel(R) Core(TM) i9-9900 CPU @ 3.10GHz",
    "Intel(R) Core(TM) i9-9900K CPU @ 3.60GHz",
    "Intel(R) Core(TM) i5-9400F CPU @ 2.90GHz",
)

_OS_PROFILES = (
    "Windows 11 Enterprise,level 22631",
    "Windows 11 Pro,level 22631",
    "Windows 11 Pro,level 26100",
    "Windows 10 Pro,level 19045",
    "Windows 10 Enterprise,level 19045",
)

_DISK_BRANDS = (
    "Samsung SSD 970 EVO Plus 500GB",
    "Samsung SSD 860 EVO 250GB",
    "WDC WD10EZEX-08WN4A0",
    "ST1000DM010-2EP102",
    "Kingston SA400S37240G",
    "CT500MX500SSD1",
    "TOSHIBA HDWD110",
)


def build_pb(app_key, guid, tm_ms, mac=None, nic=None, cpu=None, cpuid=None,
             opsys=None, disk_brand=None, serial=None, app_ver="1.60.3400.35",
             sdk="5.1.4.2", exe="Marvis.exe", net="net_0"):
    """拼一台虚拟设备的档案。所有 None 参数都从池里随机挑。"""
    if nic is None and mac is None:
        nic = random.choice(_NICS)
    if nic is not None:
        oui, nic_name = nic
    elif mac is not None:
        oui = mac[:6].lower()
        nic_name = next((n for o, n in _NICS if o == oui),
                        "Intel(R) Ethernet Connection (7) I219-V")
    if mac is None:
        mac = oui + "%06x" % random.getrandbits(24)
    cpu = cpu or random.choice(_CPUS)
    cpuid = cpuid or _CPUID
    opsys = opsys or random.choice(_OS_PROFILES)
    disk_brand = disk_brand or random.choice(_DISK_BRANDS)
    serial = serial or "%032x" % random.getrandbits(128)

    h = (pb_int(1, 1)
         + pb_str(2, str(tm_ms) + os.urandom(8).hex())
         + pb_int(3, 3)
         + pb_str(4, app_key)
         + pb_str(5, sdk)
         + pb_str(6, app_ver)
         + pb_str(7, opsys)
         + pb_str(8, guid)
         + pb_str(9, "")
         + pb_str(10, "0" * 32)
         + pb_str(11, exe)
         + pb_str(12, net)
         + pb_int(13, 1))
    d = (pb_str(20, mac)
         + pb_str(24, cpu)
         + pb_str(25, cpuid)
         + pb_str(32, guid)
         + pb_str(42, "%s,6,%s;" % (nic_name, mac))
         + pb_int(49, 0)
         + pb_int(53, 0)
         + pb_str(54, '{"C:":"0_%s_0"}' % serial[:8])
         + pb_str(55, '{"0":"%s"}' % disk_brand)
         + pb_str(56, '{%s}' % serial)
         + pb_str(57, 'C:#{%s}#0' % serial))
    return pb_str(1, h) + pb_str(2, d)


def _pad16(b):
    """把 protobuf 补到 16 的倍数。

    填充字节必须是「合法的 protobuf 字段序列」：服务端解密后会按 protobuf 解析，
    塞裸字节会让它在填充处解析失败（表现为 -11）。用 field 14 的 varint 0
    （2 字节）与 field 500 的 varint 0（3 字节）凑任意长度，两者都是未使用字段，
    解析器会当作未知字段跳过。
    """
    # need == 0 也要补满 16 字节：服务端会无条件剥掉末尾那一块，
    # 长度正好对齐时若原样发出去，最后 16 字节真实数据会被当成填充丢掉（-11）。
    need = (-len(b)) % 16 or 16
    if need == 9:
        # 官方样本就是这个形状：field 6 varint 9 + field 1 fixed64(8 个 0x09)
        return b + b"\x09" * 9
    if need % 2 == 0:
        return b + b"\x70\x00" * (need // 2)
    if need >= 3:
        return b + b"\xa0\x1f\x00" + b"\x70\x00" * ((need - 3) // 2)
    return b + b"\xa0\x1f\x00" + b"\x70\x00" * 7   # need == 1 → 补 17


def build_body(inner_pb, app_key, tm_ms, frac_us, key, iv, nonce, rsa_n, rsa_e, rsa_pad):
    pb = _pad16(inner_pb)
    inner = b"\x03\x00\x00\x00\x01" + aes_cbc_enc(pb, INNER_KEY, INNER_IV)
    pad = 16 - len(inner) % 16
    outer = aes_cbc_enc(inner + bytes([pad]) * pad, key, iv)
    ky = base64.b64encode(_rsa_encrypt(key + iv, rsa_n, rsa_e, rsa_pad))
    pms = base64.b64encode(outer)
    tm = str(tm_ms)
    nn = nonce.hex()
    sn = sign(b"1" + ky + pms + tm.encode() + nn.encode(), frac_us)
    ext = '{"app_key":%s}' % _esc_json(app_key)
    return ('{"cpt":"1","ext":%s,"ky":"%s","nn":"%s","pms":"%s","sn":"%s","tm":"%s"}'
            % (_esc_json(ext), _esc_more(ky), nn, _esc_more(pms), sn.hex(), tm))


def _esc_json(s):
    if isinstance(s, str):
        s = s.encode()
    return '"' + _esc_more(s) + '"'


def _esc_more(s):
    """按字节转义，输出与输入一一对应（每个字节 → 一个 ≤0xFF 的字符）。

    调用方必须用 ``latin-1`` 把结果编回字节：若按 UTF-8 编，≥0x80 的字节会被拆成
    两个字节，报文就悄悄变了（服务端只会回 -17，很难看出是这里的问题）。
    """
    out = []
    for b in s:
        c = chr(b)
        if c in ('"', "\\"):
            out.append("\\" + c)
        elif c == "/":
            out.append("\\/")
        elif b < 0x20:
            out.append("\\u%04x" % b)
        else:
            out.append(c)
    return "".join(out)


def _rsa_encrypt(data, n, e, pad_bytes):
    k = (n.bit_length() + 7) // 8
    if len(pad_bytes) < 8:
        raise ValueError("RSA PKCS#1 v1.5 至少需要 8 字节填充")
    if len(pad_bytes) + len(data) + 3 != k:
        raise ValueError("RSA 填充后长度不匹配：%d + %d + 3 != %d"
                         % (len(pad_bytes), len(data), k))
    em = b"\x00\x02" + pad_bytes + b"\x00" + data
    return pow(int.from_bytes(em, "big"), e, n).to_bytes((n.bit_length() + 7) // 8, "big")


# ------------------------------------------------------------- 网络
def _aes_cbc_dec(data, key, iv):
    """只用于回解响应：逐块解密，与加密侧策略一致（不做去填充）。"""
    rk = _expand(key)
    out, prev = b"", iv
    for i in range(0, len(data), 16):
        blk = data[i:i + 16]
        out += bytes(a ^ b for a, b in zip(_INV_BLOCK(blk, rk), prev))
        prev = blk
    return out


def _make_inv():
    def inv(blk, rk):
        nr = len(rk) - 1
        s = [b ^ k for b, k in zip(blk, rk[nr])]
        for rnd in range(nr - 1, -1, -1):
            # InvShiftRows + InvSubBytes
            t = [0] * 16
            for c in range(4):
                for r in range(4):
                    t[4 * c + r] = _INV_SBOX[s[4 * ((c - r) % 4) + r]]
            s = t
            s = [b ^ k for b, k in zip(s, rk[rnd])]
            if rnd:
                u = []
                for c in range(4):
                    a = s[4 * c:4 * c + 4]
                    u += [_mul(a[0], 14) ^ _mul(a[1], 11) ^ _mul(a[2], 13) ^ _mul(a[3], 9),
                          _mul(a[0], 9) ^ _mul(a[1], 14) ^ _mul(a[2], 11) ^ _mul(a[3], 13),
                          _mul(a[0], 13) ^ _mul(a[1], 9) ^ _mul(a[2], 14) ^ _mul(a[3], 11),
                          _mul(a[0], 11) ^ _mul(a[1], 13) ^ _mul(a[2], 9) ^ _mul(a[3], 14)]
                s = u
        return bytes(s)
    return inv


_INV_SBOX = [0] * 256
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i

_INV_BLOCK = _make_inv()


def fetch(app_key="0WIN06Y06DKV1IUQ", timeout=15, mac=None, no_log=False):
    """向 /ola/v2 申请一枚 qimei36，并把这次真实用的设备画像记到 q36_log.tsv。

    ``mac`` 传 12 位十六进制时按这台虚拟设备申请（同一个 MAC 始终得到同一枚）；
    不传就随机挑一套画像。``no_log=True`` 不写台账。
    """
    guid = os.urandom(16).hex().upper()
    key, iv, nonce = os.urandom(16), os.urandom(16), os.urandom(8)
    pad_bytes = bytes((b % 255) + 1 for b in os.urandom(221))
    now = time.time()
    tm_ms = int(now * 1000)
    frac_us = int((now % 1) * 1_000_000)
    # 画像在这里一次选定再传下去：台账记的必须就是真实发出去的那份
    cpu = random.choice(_CPUS)
    opsys = random.choice(_OS_PROFILES)
    if mac:
        mac = mac.replace(":", "").replace("-", "").lower()
        nic = next(((o, n) for o, n in _NICS if o == mac[:6]), None)
        if nic is None:
            # 池里没有这个 OUI：网卡名用池里最常见的一种，至少台账和报文一致
            nic = (mac[:6], "Intel(R) Ethernet Connection (7) I219-V")
    else:
        nic = random.choice(_NICS)
        mac = nic[0] + "%06x" % random.getrandbits(24)
    pb = build_pb(app_key, guid, tm_ms, mac=mac, nic=nic, cpu=cpu, opsys=opsys)
    body = build_body(pb, app_key, tm_ms, frac_us, key, iv, nonce, RSA_N, RSA_E, pad_bytes)
    req = urllib.request.Request(
        "https://snowflake.qq.com/ola/v2", data=body.encode("latin-1"),
        headers={"Content-Type": "application/json",
                 "User-Agent": "Firefox/89.0 Windows",
                 "Connection": "close"})
    raw = urllib.request.urlopen(req, timeout=timeout).read()
    resp = json.loads(raw)
    if resp.get("code") != 0:
        raise RuntimeError("server code=%s %s" % (resp.get("code"), resp.get("msg") or ""))
    plain = _aes_cbc_dec(base64.b64decode(resp["data"]), key, iv)
    q36 = _check_q36(_pb_fields(plain))
    if not no_log:
        _log_q36(q36, mac, nic[1], cpu, opsys, app_key)
    return q36


LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "q36_log.tsv")


def _log_q36(q36, mac, nic_name, cpu, opsys, app_key):
    """把「设备画像 → qimei36」落到 q36_log.tsv，第一行是表头。"""
    try:
        new = not os.path.exists(LOG_PATH)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            if new:
                f.write("time\tqimei36\tmac\tnic\tcpu\topsys\tapp_key\n")
            f.write("\t".join([
                time.strftime("%Y-%m-%d %H:%M:%S"), q36, mac, nic_name, cpu, opsys, app_key
            ]) + "\n")
    except OSError:
        pass  # 日志只是留痕，写不进去不应该让取票失败


def _pb_fields(b):
    """扫一遍顶层 protobuf 字段，返回 {字段号: bytes 或 int}（同号取第一次出现的）。

    响应尾部有 0x0e 这类不合法 wire type 的填充，遇到就停，不当作错误。
    """
    out = {}
    i = 0
    while i < len(b):
        try:
            key, i = _read_varint(b, i)
        except IndexError:
            break
        f, w = key >> 3, key & 7
        try:
            if w == 2:
                l, i = _read_varint(b, i)
                v = b[i:i + l]
                if len(v) < l:
                    break
                i += l
                out.setdefault(f, v)
            elif w == 0:
                v, i = _read_varint(b, i)
                out.setdefault(f, v)
            elif w == 1:
                i += 8
            elif w == 5:
                i += 4
            else:
                break
        except IndexError:
            break
    return out


_Q36_RE = re.compile(r"[0-9a-f]{36}")
_TICKET_RE = re.compile(r"[0-9a-f]{56}")


def _check_q36(fields):
    """确认拿到的是真指纹而不是占位值。

    协议文档第 11 节：appKey 不在白名单时 code 仍是 0，但 field 1 是占位值；
    这种响应没有 field 3 的 56 位 ticket。占位值一旦落库，之后请求全 403 且很难
    定位，所以在源头拦掉，让调用方看到明确的异常。
    """
    v = fields.get(1)
    text = v.decode("ascii", "replace") if isinstance(v, bytes) else ""
    if not _Q36_RE.fullmatch(text):
        raise RuntimeError("响应 field 1 不是 36 位十六进制 qimei36：%r" % (v,))
    if len(set(text[:24])) < 3:
        raise RuntimeError("qimei36 前缀退化，疑似占位值：%s" % text)
    ticket = fields.get(3)
    t = ticket.decode("ascii", "replace") if isinstance(ticket, bytes) else ""
    if not _TICKET_RE.fullmatch(t):
        raise RuntimeError("响应缺少 56 位 ticket，疑似占位值（app_key 可能不在白名单）：%s" % text)
    return text


def _pb_first_string(b):
    v = _pb_fields(b).get(1)
    if not isinstance(v, bytes):
        raise ValueError("qimei36 not found")
    return v.decode("ascii", "replace")


def _read_varint(b, i):
    r = s = 0
    while True:
        x = b[i]
        i += 1
        r |= (x & 0x7f) << s
        s += 7
        if not x & 0x80:
            return r, i


def _assign(ids, app_key="0WIN06Y06DKV1IUQ", no_log=False):
    """一个账号一枚 qimei36：生成后写进 accounts.qimei36（走 admin 接口，热生效）。"""
    import sqlite3

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg_path = os.path.join(root, "config.json")
    cfg = json.load(open(cfg_path)) if os.path.exists(cfg_path) else {}
    port = int(cfg.get("port") or 8088)
    data_dir = cfg.get("data_dir") or "data"
    if not os.path.isabs(data_dir):
        data_dir = os.path.join(root, data_dir)
    db = sqlite3.connect(os.path.join(data_dir, "marvis.db"))
    rows = db.execute("SELECT id, qimei36, note FROM accounts ORDER BY id").fetchall()
    if ids:
        targets = [r for r in rows if r[0] in ids]
        missing = set(ids) - {r[0] for r in targets}
        if missing:
            raise SystemExit("没有这些账号：%s" % sorted(missing))
    else:
        targets = [r for r in rows if not (r[1] or "").strip()]

    if not targets:
        print("没有需要分配指纹的账号")
        return

    for acc_id, old, note in targets:
        q36 = fetch(app_key, no_log=no_log)
        body = json.dumps({"qimei36": q36}).encode()
        req = urllib.request.Request(
            "http://127.0.0.1:%d/admin/accounts/%d/qimei" % (port, acc_id),
            data=body, headers={"Content-Type": "application/json"}, method="POST")
        try:
            resp = json.loads(urllib.request.urlopen(req, timeout=10).read())
        except Exception as e:  # 服务没起、端口不对
            raise SystemExit("账号 %d 写入失败：%s" % (acc_id, e))
        print("账号 %-3d %s -> %s%s" % (
            acc_id, (old or "(空)")[:12], q36,
            "" if resp.get("ok") else "  [接口返回异常：%r]" % resp))
        if note:
            print("      note=%s" % note)


def _main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="离线生成 QIMEI36")
    ap.add_argument("--mac", help="指定网卡地址（12 位十六进制，可带冒号）；"
                                  "同一个 MAC 始终对应同一枚，配 -n 会打印重复值")
    ap.add_argument("-n", "--count", type=int, default=1, help="取几枚，默认 1")
    ap.add_argument("--app-key", default="0WIN06Y06DKV1IUQ", help="应用 appKey")
    ap.add_argument("--no-log", action="store_true", help="不写 q36_log.tsv")
    ap.add_argument("--assign", nargs="*", metavar="ID",
                    help="给账号分配指纹：不带参数=只补空账号，带 ID=强制覆盖这些账号")
    args = ap.parse_args(argv)

    if args.assign is not None:
        return _assign([int(x) for x in args.assign], app_key=args.app_key, no_log=args.no_log)

    mac = None
    if args.mac:
        mac = args.mac.replace(":", "").replace("-", "").lower()
        if len(mac) != 12 or any(c not in "0123456789abcdef" for c in mac):
            ap.error("--mac 需要 12 位十六进制")

    for _ in range(max(1, args.count)):
        print(fetch(args.app_key, mac=mac, no_log=args.no_log))


if __name__ == "__main__":
    _main()
