import gzip
import ipaddress
import random
from bisect import bisect_right

from app.asn import AsnDb


def legacy_lookup(path):
    # Representation and bisect rules from v0.8.5.
    families = {4: ([], [], [], []), 6: ([], [], [], [])}
    names = {}
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as file:
        for line in file:
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 5:
                continue
            asn = int(fields[2]) if fields[2].isdigit() else 0
            if not asn:
                continue
            try:
                start, end = map(ipaddress.ip_address, fields[:2])
            except ValueError:
                continue
            starts, ends, numbers, countries = families[start.version]
            starts.append(int(start))
            ends.append(int(end))
            numbers.append(asn)
            countries.append(fields[3])
            names.setdefault(asn, fields[4])

    def lookup(ip):
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return None
        starts, ends, numbers, countries = families[addr.version]
        i = bisect_right(starts, int(addr)) - 1
        if i >= 0 and int(addr) <= ends[i]:
            asn = numbers[i]
            return asn, countries[i], names[asn]
        return None

    return lookup


def test_compact_index_matches_legacy_lookup(tmp_path):
    path = tmp_path / "asn.tsv.gz"
    rows = [
        ("0.0.0.0", "0.0.0.0", 1, "", ""),
        ("0.0.1.0", "0.0.1.15", 0, "XX", "Unassigned"),
        ("1.2.3.4", "1.2.3.255", 200, "US", "First name"),
        ("1.2.3.4", "1.2.3.8", 201, "JP", "Shared name"),
        ("1.2.3.7", "1.2.3.9", 202, "CN", "Shared name"),
        ("010.2.3.4", "10.2.3.255", 300, "XX", "Invalid"),
        ("255.255.255.255", "255.255.255.255", 0xFFFFFFFF, "ZZ", "Last address"),
        ("::", "::1", 200, "DE", "Later name ignored"),
        ("::ffff:10.0.0.1", "::ffff:a00:ff", 202, "US", "Shared name"),
        ("::ffff:010.1.2.3", "::ffff:10.1.2.4", 301, "XX", "Invalid"),
        ("2001:DB8::%scope", "2001:db8::f", 203, "CN", "国际"),
        ("2001:db8:0:0:0001::", "2001:db8::1:0:0:ff", 202, "US", "Shared name"),
        ("ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", 3, "-", "Last"),
    ]
    with gzip.open(path, "wt", encoding="utf-8") as file:
        file.write("incomplete\n")
        for row in rows:
            file.write("\t".join(map(str, row)) + "\n")

    old = legacy_lookup(path)
    db = AsnDb()
    assert db.load(str(path))
    assert db.rows == len(rows) - 3

    queries = {"", "invalid", "[::1]", "10.2.3.4", "::ffff:10.1.2.3", "2001:db8::1%scope"}
    randomizer = random.Random(17)
    for start, end, *_ in rows:
        try:
            first, last = map(ipaddress.ip_address, (start, end))
        except ValueError:
            continue
        for n in (int(first) - 1, int(first), int(last), int(last) + 1,
                  *(randomizer.randint(int(first), int(last)) for _ in range(30))):
            if 0 <= n < (1 << first.max_prefixlen):
                queries.add(str(type(first)(n)))
    for ip in sorted(queries):
        assert db.lookup(ip) == old(ip), ip
        assert db.lookup(ip) == old(ip), ip  # cache hits must agree too
    assert db.names[201] is db.names[202]
