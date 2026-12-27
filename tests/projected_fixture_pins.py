"""Exact byte pins for recorded fixtures before and after public exposure.

The exporter preserves decoded JSON path values while escaping their literal
spelling. A source digest therefore cannot also identify the projected bytes.
The source anchors below stay fixed; the separate projected pins are derived
by ``tests/regen_projected_fixture_pins.py`` through the real exporter.
"""

from __future__ import annotations

import json
from pathlib import Path
import re

from tests.export_inventory import export_policy_is_present


ROOT = Path(__file__).resolve().parents[1]
PINS_RELATIVE = "tests/fixtures/projected-fixture-pins.v0.json"
SOURCE_FIXTURE_DIGESTS = {
    "tests/fixtures/bus-scale-census/cross-python-contract.v0.json":
        "1e5d965abd9a346b5f3e226669fa2b057e8906e4c095ee38e3cf0e6c108fb69a",
    "tests/fixtures/bus-scale-census/ssh-qualification-contract.v0.json":
        "68816bc3233590cdcfc0ee1185e5427798c412f2a0a7c285df7b96bb7932528b",
    "tests/fixtures/bus-scale-census/attended-pairing-contract.v0.json":
        "f0754d52e0786d434c16c61edac9fcb04ca5be8b9956bf45604c6fa750afe60a",
    "tests/fixtures/bus-scale-census/node-questions-contract.v0.json":
        "4f2e2389867b82bd28ebba58c0c5415fa92f19c12e0ec67caf3593bea2de0afe",
    "tests/fixtures/bus-scale-census/installed-listener-contract.v0.json":
        "fad6b41c2e9dbfee6615583732d6d738e99bcc417a5942538d3305570852208f",
    "tests/fixtures/bus-scale-census/installed-pairing-contract.v0.json":
        "430229a0b1c6b01c895a576e85273134f15a5b35d667557f680d8c4bc1ec5660",
    "tests/fixtures/bus-scale-census/net-cross-prune-contract.v0.json":
        "cdc305437091d070a678d401dd154857a32be7a0c4375c368a25ac517ae25857",
    # The reviewed status amendment (wave-3 composition, OPUS-RULED): status keys projected on read.
    "tests/fixtures/bus-scale-census/status-live-read-amendment.v0.json":
        "cfa0b8ed80761496ec0b6a22c648523cee76c8644508e704fcc8d1dc3b34871a",
    "tests/fixtures/bus-scale-census/native-command-contract-dca44932.json":
        "cf70f08cec6725a53cb58066833495fa68a4b68e16c81bf5b0507b9b2f31889b",
    "tests/fixtures/bus-scale-census/native-command-contract-1f2f40f6.json":
        "a1fb6f496762b9c56164ecef3eb6d6c189f3698cd9c0c38b27206fd2328560f8",
    "tests/fixtures/bus-scale-census/native-command-contract-f971841e.json":
        "81ebacc8fa0a9661d3e4e8fb268eac3fd88ee4a4b3f544bb0964556572502faf",
    "tests/fixtures/bus-scale-census/native-command-amendment-7d0c404e.json":
        "0aae1d48ec08b1ffb4bf8997e96bdc37e890bdc152819cf7af297bd7026c45b8",
    "tests/fixtures/bus-scale-census/native-command-amendment-d6263c86.json":
        "49ebe13c9764e4f7653466a05364301615d15e13f23675f4517df80e4abf3f49",
    "tests/fixtures/bus-scale-census/native-command-amendment-7faae5cd.json":
        "f97fca08deced2ecd016a7b849e4367e5118fdd5a3be6268ad99b36f68fcfc7a",
    "tests/fixtures/bus-scale-census/native-command-amendment-4aa55427.json":
        "c19992536c3309ca5dfa69ab1bf0ad89220bc6ace61b95d54c301c3ed0c85c3a",
    "tests/fixtures/bus-scale-census/native-command-amendment-0aeb5d0a.json":
        "1d564e1d88343cd278a709e56a90063b59615ec9bedae81c29b645872bb21140",
    "tests/fixtures/bus-scale-census/native-command-amendment-422e614b.json":
        "0e99b3cc1e47c53f2e9f220cea39f8ba5c8e8e440a0b03436c1c0bcf3c8a4c06",
    "tests/fixtures/bus-scale-census/native-command-amendment-993dc54d.json":
        "4bfd72ffd72ecb16a6592e760926d10de3ff5f6846f4a519bcbe3d09f31b3324",
    "tests/fixtures/node-spinup-command-contract.v0.json":
        "57c5fd86638fff7456513814f152d5abfe2102253e55fc60aeaa6093087d1e80",
    "tests/fixtures/update-prepare-command-contract.v0.json":
        "0b7be914b7be262b9337d65e27e09483d701095f4a1e4b6e33b53a62f91d76e1",
    "tests/fixtures/g1-witness-artifact/native-completed.json":
        "9542c2030e6a4a08412e46ebac89205144768333e2bb0f64ceea3f9025cac30d",
}
_DIGEST = re.compile(r"[0-9a-f]{64}")


def expected_fixture_sha256(path: Path) -> str:
    """Choose one exact pin for this tree, never bless the bytes being read."""

    relative = path.relative_to(ROOT).as_posix()
    source_digest = SOURCE_FIXTURE_DIGESTS[relative]
    document = json.loads((ROOT / PINS_RELATIVE).read_text(encoding="utf-8"))
    if (type(document) is not dict or set(document) != {"schema_version", "fixtures"}
            or type(document["schema_version"]) is not int
            or document["schema_version"] != 0
            or type(document["fixtures"]) is not dict
            or set(document["fixtures"]) != set(SOURCE_FIXTURE_DIGESTS)):
        raise ValueError("projected fixture pin document has an invalid population")
    for name, row in document["fixtures"].items():
        if (type(row) is not dict
                or set(row) != {"source_sha256", "projected_sha256", "adapters"}
                or row["source_sha256"] != SOURCE_FIXTURE_DIGESTS[name]
                or type(row["projected_sha256"]) is not str
                or not _DIGEST.fullmatch(row["projected_sha256"])
                or type(row["adapters"]) is not list
                or any(type(item) is not str for item in row["adapters"])):
            raise ValueError("projected fixture pin document changed its source binding")
    if export_policy_is_present(ROOT):
        return source_digest
    return document["fixtures"][relative]["projected_sha256"]
