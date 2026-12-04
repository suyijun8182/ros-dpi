"""Offline replay of the scheduled checks following startup cache loads."""
import gzip
import os
import time
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path

import pytest

from app import main
from app.asn import MAX_AGE, AsnDb

list_module = import_module("app.classify.lists")
ASN_ROW = b"1.0.0.0\t1.0.0.255\t13335\tUS\tCloudflare\n"


@pytest.mark.parametrize("stale", [False, True])
def test_startup_checks_reuse_unchanged_libraries(tmp_path, monkeypatch, stale):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "get_settings", lambda: type("Settings", (), {
        "asn_db": True, "china_db": False, "iplist_db": False,
        "bm7_db": False, "hagezi_db": True, "ut1_db": False,
    })())
    monkeypatch.setattr(main, "_auto_update_on", lambda: True)
    monkeypatch.setattr(list_module, "_enabled", lambda sid: sid == "hagezi")
    monkeypatch.setattr(list_module, "HAGEZI", [("nsfw", "gen_adult")])
    lists = list_module.Lists()
    asn = AsnDb()
    monkeypatch.setattr(main, "asndb", asn)
    monkeypatch.setattr(list_module, "lists", lists)

    asn_path = Path(asn.path())
    asn_path.write_bytes(gzip.compress(ASN_ROW, mtime=1))
    rule_dir = Path(lists._dir("hagezi"))
    rule_dir.mkdir(parents=True)
    rule_data = b"adult.example.test\n"
    (rule_dir / "nsfw.txt").write_bytes(rule_data)
    stamp = rule_dir / ".stamp"
    stamp.touch()
    if stale:
        expired = time.time() - MAX_AGE - 10
        os.utime(asn_path, (expired, expired))
        os.utime(stamp, (expired, expired))

    downloads = []

    @contextmanager
    def stream(method, url, **kwargs):
        downloads.append(url)

        class Response:
            status_code = 200

            def raise_for_status(self):
                pass

            def iter_bytes(self, size):
                yield gzip.compress(ASN_ROW, mtime=2) if "iptoasn" in url else rule_data

        yield Response()

    monkeypatch.setattr(list_module.httpx, "stream", stream)

    main._load_rule_cache()
    first_asn_index = asn._v4
    first_rule_index = lists.cat
    main._auto_update_db(asn.update)()
    main._auto_update_db(lists.update)()
    assert len(downloads) == (2 if stale else 0)
    assert asn.version == lists.version == 1
    assert asn._v4 is first_asn_index
    assert lists.cat is first_rule_index
    assert asn.lookup("1.0.0.1") == (13335, "US", "Cloudflare")
    assert lists.category("adult.example.test") == "gen_adult"
    assert time.time() - asn.updated < 10
    assert time.time() - lists.rows()[0]["updated"] < 10
