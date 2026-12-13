# Native tuning-generator fixture

`tuning-generator.kicad_pcb` is an unmodified copy of KiCad's
[`qa/data/pcbnew/tuning_generators_load_save.kicad_pcb`](https://github.com/KiCad/kicad-source-mirror/blob/10.0.8/qa/data/pcbnew/tuning_generators_load_save.kicad_pcb)
from the `10.0.8` tag. Its SHA-256 is
`63bf8cdf807d32e4ebf53ffbd4e872455e1a435d4932ddfb227139e9c4a5cc39`.
Refer to the upstream KiCad source distribution for its licensing notices.

The board contains one persistent length-tuning pattern with UUID
`4f22a815-3048-42b3-86fa-eb71720d35ae`, its track geometry, and a board drawing.
It reproduces the error reported in issue #930: some SWIG bindings expose the generator collection's
elements as opaque pointers that cannot be passed directly to KiCad's
`BOARD_ITEM` formatter.

Native tests copy this board into temporary storage before loading it. They
resolve the known UUID independently of the code under test, compare native
serialization, and exercise unsaved changes, multiple patterns, and the empty
patterns that KiCad intentionally omits from serialized output. Fixture and
source-board state must remain unchanged during generator discovery.

The font-preservation case creates a separate donor board containing an embedded
DejaVu Sans font, serializes that donor, and loads a fresh source board with the
same font payload and `embedded_fonts no`. Its expected embedded bytes come from
the donor's output before any source-board serialization. This catches removal
of retained fonts on the first discovery read. Direct text-font getters also
check font choices; the stock SWIG bindings expose embedded-file collections as
opaque pointers, so those getters cannot independently inspect the payload.

The payload-budget case generates a deterministic VRML grid mesh in temporary
storage: 25,600 vertices and 50,562 triangles, with more than one MiB of model
data. It uses valid Zstandard raw blocks and Base64 without additional test
dependencies. KiCad loads the model as embedded data and a separate donor save
normalizes its legacy SHA-256 checksum before the source board is loaded. The
case checks byte-for-byte payload preservation and records all three discovery
timings in the native metrics artifact. Each read must satisfy the existing
250 ms strict target or explicitly selected 500 ms CI ceiling. This measures
embedded-data serialization cost; it does not render or validate the model in
the 3D viewer.
