"""Brotli has no Python twin (without this package archivey decodes it with the
``brotli`` package), so these tests check the decoder against stored streams and against
itself. ``tests/test_kernels.py`` in archivey compares it with ``brotli``."""

from __future__ import annotations

import base64
import os
import random

import pytest

if os.environ.get("SPEEDUPS_REQUIRED") == "1":
    import archivey_speedups  # CI: a missing build must fail, not skip
else:
    archivey_speedups = pytest.importorskip("archivey_speedups")

from archivey_speedups import CorruptDataError, brotli

TEXT = b"".join(b"line %d of the text\n" % (i * i % 97) for i in range(20_000))
RANDOM = random.Random(1).randbytes(300)
# Each stream as brotli 1.2 writes it, with its data. The three texts are quality 0, 5
# and 11 with ``lgwin`` 10, 16 and 24, the first of them cut short.
STREAMS = {
    "empty": (
        base64.b85decode("I{"),
        b"",
    ),
    "text_q0": (
        base64.b85decode(
            "gZ}{lfU2sh>i;g66CaMYtj7ZjhyVzPT=<~>ch$e=-s+xFUEaoUSG-tQSlHND)ys_P;KPR>gTY`NX"
            "R@jWgTY`h7|fy0h*XqD;jqw7viAgEscd4yI244qWS7BrchN6*(SLU__UHP=IBs{*PrsM_it}<jm%"
            "Hd+4ln!ZF8UGta$K*w81HfY;@V|DQ@-qv-^=me?xLSryzDRNUs#LN@9>xXhu{l-xr_ei`?6ngzOW"
            "YF?>t`iFPV$+-0q?ukiP6+_{(u$?(!NK{3DJR)`}PB?JoN6_p*N=yzI~Q%YNnivY&ap?7QE~Yf<_"
            "S{mcGk`?9}9zU;5x7uMojzrGrN@?#vr^8f%qRaI5>f7i>24@WmMHFLA$fdxbW1Vk=;5Qu8%Cf(X("
            "KShhW@+1<8j6^266l;;lNF)-8#LIN7MIw<%Boc`Yb=@#lC=f!;Uu7pJ#L>zq;=R!Z(c9y@fIei5<"
            "E3L<C(zByK04W#&T$+-FSFT)m*f3_o;Gsa8|Z5{$N2}wa|1K+xPQR-Hqh;T_KP07<=M}L?5&eM+`"
            "#^AWG{J+?*{tlWG}lpWA#sGx2HMI4a_X`4Vit!*<Eq4mj^k{8=UcGD&5kYkTcI`oSD9dKeRzkh@$"
            "}"
        ),
        TEXT[:2000],
    ),
    "text_q5": (
        base64.b85decode(
            "^#30Kh^m{%s0&HAuIr?@AR(v=D6$g(4j%-|1)8L?$;pdCbxy;K$43Neh3@@6-(L5UrswScT<!q_h"
            "q*xe5LJ1$n6p&+W|&Oj2llOF!zwG6Ea%38m`%NMR>kKq$VcK^GN<CJFqUc1l`EJo$DfK?>E>V~2v"
            "1>^DNNBS+?5y;+`wJKei?T4m9x)or2mUL#6#Q*Vu5UpR8GFq23~!XuFP&@SF(HA<(vjKzGjOv=vm"
            "eB?2AHb2{nh>L=B_XZAd#=T7D`vm7TN2k4)Ft7yq#dN~y{M_`|>l{D}4c9{@-I#9;yG-UsOaKLC&"
            "bh{FQVy$^^p2LKWPaaaH%1^@"
        ),
        TEXT,
    ),
    "text_q11": (
        base64.b85decode(
            "UuO;mz(`g5^P-vRLY#vq6!?Gq69M2RlY>?r@Qj+#ODaE^pw4ZIkxzF8!eDt#Ki~hIrfcQh4uoO{g"
            "gAqNh6u%?bO?HQcNdFw$OUGR@h=c27DyN%YKngph;a{XS$As)fChjD2~_ZajsPR-(_6p%3YKH2F^"
            "=E~yjJRtvpR(^0(7{8g%<Y^uV(z1ej)zpQYH8U+-(Ah895NQ(s9tkX)vpY2++hlV82_F`O0Gdo&E"
            "(z3;"
        ),
        TEXT,
    ),
    "random": (
        base64.b85decode(
            "i<N-&v1KAkShtbiYVp`GK4HzoyN1Kj#3v9uG)zH>>n|RA)zp4OZ_dJ_*b#GK5aoCq%+98kb}nHS#"
            "_7o|nZGrRE(aKbEaZHs$3X|?Y_R0Av-H)Cg34ot(#dXi4uPA6$t1&Bab(1%1&RPz8X~eS<pgp=Ju"
            "XE4*tWPeenibNDUdqB)K!<FLjCa{k1HBE^TXzo5kpbjzSIZf=C%d7o`VM6r%0wA0-B0HL0bY!6m0"
            "O>ikRWgnU-PsXT7iA4s$m`3={bE)DLXndC|FtH*W{LxDto`$iO&{=z+taW*KnrKW*?7jqQGlG>DB"
            "kY^ytf(tlXr5gI!^@<pww2m&~oc+J9;lBjj}O2+f5ATLVUi7)MSS%3w)#ENR3f@{|BsF3PM%5#nb"
        ),
        RANDOM,
    ),
    "run": (
        base64.b85decode("TR%b%Kms5h3nV}10R"),
        bytes(1_000_000),
    ),
}
# TEXT (quality 5) flushed, with no end.
FLUSHED = base64.b85decode(
    "t1|}!Kvdm4MqNm{bzLXL1qnf2K#`pQaQGltF3=>EO-^1Es&g7<JU${&D|GMo`S!Y(G(Bhk=W-7iI"
    "Lrmwhp5W4#hj(mH^XEKKd^5d8&+AlWH~n$#BA!7vnoD^K|T`Sk~tM$g|SS7u3W)%IsR1CN;d}^L3"
    "j$QOks*v;jYA(;0Ep*_RFxVubh2$BmH00As*sh5DR2$q;m3=Ht_1BbY*rMyOQ0@F6T6`@ikkVLC>"
    "m|XI~UjOQ<>2CTbY9ZbRD1((+TWsqCCBeq_4FzW9$#P)b!6z#r4U;74o#"
)


def _decode(
    data: bytes, piece: int, max_length: int
) -> tuple[bytes, brotli.Decompressor]:
    """Decode ``data`` in pieces, giving input only when it is asked for."""
    decoder = brotli.Decompressor()
    out = bytearray()
    pos = 0
    while not decoder.eof:
        chunk = b""
        if decoder.needs_input:
            if pos >= len(data):
                break
            chunk = data[pos : pos + piece]
            pos += len(chunk)
        got = decoder.decompress(chunk, max_length)
        assert max_length < 0 or len(got) <= max_length
        out += got
    if decoder.eof:
        assert decoder.decompress(data[pos:]) == b""
    return bytes(out), decoder


@pytest.mark.parametrize("piece, max_length", [(1 << 30, -1), (997, 65536), (7, -1)])
@pytest.mark.parametrize("tail", [b"", bytes(8), b"after the end"])
@pytest.mark.parametrize("name", STREAMS)
def test_decodes_and_finds_the_end(
    name: str, tail: bytes, piece: int, max_length: int
) -> None:
    stored, data = STREAMS[name]
    out, decoder = _decode(stored + tail, piece, max_length)
    assert out == data
    assert decoder.eof
    assert decoder.unused_data == tail
    assert not decoder.needs_input


@pytest.mark.parametrize("name", ["text_q0", "text_q5", "text_q11"])
def test_a_cut_stream_gives_its_bytes_and_asks_for_more(name: str) -> None:
    stored, _ = STREAMS[name]
    before = 0
    for cut in range(0, len(stored), 7):
        out, decoder = _decode(stored[:cut], 50, -1)
        assert TEXT.startswith(out)
        assert len(out) >= before
        before = len(out)
        assert decoder.needs_input and not decoder.eof
        assert decoder.unused_data == b""
    assert before > 0


def test_damage_raises_after_the_bytes_before_it() -> None:
    decoder = brotli.Decompressor()
    out = bytearray()
    # All in one call, which makes the brotli package drop what it decoded.
    chunk = FLUSHED + b"\xff" * 8
    with pytest.raises(CorruptDataError, match="^the Brotli stream is damaged$"):
        while True:
            got = decoder.decompress(chunk, 5000)
            chunk = b""
            assert 0 < len(got) <= 5000
            out += got
    assert bytes(out) == TEXT
    assert not decoder.needs_input and not decoder.eof
    with pytest.raises(CorruptDataError):
        decoder.decompress(b"more")


def _before_the_error(data: bytes, piece: int, max_length: int) -> bytes:
    """The output of a damaged stream."""
    decoder = brotli.Decompressor()
    out = bytearray()
    pos = 0
    with pytest.raises(CorruptDataError):
        while True:
            chunk = data[pos : pos + piece] if decoder.needs_input else b""
            pos += len(chunk)
            out += decoder.decompress(chunk, max_length)
    return bytes(out)


def _outcome(data: bytes, piece: int, max_length: int) -> tuple[bytes, str]:
    try:
        out, decoder = _decode(data, piece, max_length)
    except CorruptDataError:
        return b"", "damaged"
    return out + decoder.unused_data, "end" if decoder.eof else "cut"


def test_an_error_is_raised_by_a_call_that_asks_for_nothing() -> None:
    """Once the output before it is handed out, and not sooner."""
    # ``RANDOM``, then a block header that no stream has.
    data = STREAMS["random"][0][:-1] + b"\xff"
    decoder = brotli.Decompressor()
    out = decoder.decompress(data, 10)
    while len(out) < len(RANDOM):
        assert decoder.decompress(b"", 0) == b""
        out += decoder.decompress(b"", 100)
    assert out == RANDOM
    with pytest.raises(CorruptDataError):
        decoder.decompress(b"")
    for max_length in (0, 5, -1):
        with pytest.raises(CorruptDataError):
            decoder.decompress(b"", max_length)


def test_damaged_streams_end_the_same_however_they_are_split() -> None:
    rng = random.Random(5)
    seen = set()
    for _ in range(300):
        stored = bytearray(STREAMS[rng.choice(["text_q0", "text_q5", "random"])][0])
        for _ in range(rng.randrange(1, 4)):
            stored[rng.randrange(len(stored))] ^= 1 << rng.randrange(8)
        data = bytes(stored)
        whole = _outcome(data, 1 << 30, -1)
        assert _outcome(data, rng.choice([1, 50]), -1) == whole
        assert _outcome(data, 1 << 30, 40_000) == whole
        if whole[1] == "damaged":
            # The input's split can move the end of the output, and max_length cannot.
            one, pieces = (_before_the_error(data, n, -1) for n in (1 << 30, 7))
            assert one.startswith(pieces) or pieces.startswith(one)
            assert _before_the_error(data, 1 << 30, 13) == one
        seen.add(whole[1])
    assert seen == {"end", "cut", "damaged"}
