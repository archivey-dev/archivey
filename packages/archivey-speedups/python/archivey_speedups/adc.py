"""Apple Data Compression (ADC), as old UDIF disk images store a run, decoded whole to
the size the image records."""

from archivey_speedups._speedups import adc_decompress as decompress

__all__ = ["decompress"]
