"""Position lists over normalized public keys. Result metadata lives in pages."""
from base64 import b64encode
from collections import defaultdict
import re

PAGE = 128
BUCKETS = 512


def encode(values):
    """Unsigned LEB128 gaps between strictly ordered positions or ordinals."""
    buf = bytearray()
    previous = 0
    for value in values:
        gap = value - previous
        if gap < 0:
            raise ValueError("unordered postings")
        while gap >= 128:
            buf.append(128 | (gap & 127))
            gap >>= 7
        buf.append(gap)
        previous = value
    return b64encode(buf).decode("ascii")


def publish_search(save, slot, records, events, groups):
    # Each term can match at any offset, including across aliases and ID.
    # A stride larger than any key keeps adjacent records disjoint.
    keys = [row[1]+" "+alias+" "+row[0] for row,alias in records]
    keys.extend(" ".join(str(x or "") for x in (title,label,date))
                for _,title,date,label in events)
    keys = [re.sub(r"[\s·年]", "", key.lower()) for key in keys]
    stride = max(map(len,keys), default=0) + 1
    postings = defaultdict(list)
    exact = defaultdict(list)
    filters = defaultdict(list)
    by_id = {g["t"]:g for g in groups}
    for i, key in enumerate(keys):
        for char in set(key):
            postings[char].append(i)
        for j in range(len(key)-1):
            postings[key[j:j+2]].append(i*stride+j)
        if i < len(records):
            row = records[i][0]
            for value in set(row[:2]):
                exact[value].append(i)
            tags = set(row[6])
            for tid in row[5]:
                g = by_id[tid]
                tags.update((str(g["y"]), g["s"], str(g["y"])+"/"+g["s"]))
        else:
            tags = {str(events[i-len(records)][2] or "")[:4]}
        for tag in tags:
            filters[tag].append(i)
    for name, values in (("term",postings),("exact",exact),("filter",filters)):
        buckets = defaultdict(dict)
        for key, ids in sorted(values.items()):
            buckets[slot(key,BUCKETS)][key] = encode(ids)
        for n, data in buckets.items():
            save(name+str(n),data)
    for kind, values in (("rows",[row for row,_ in records]),("catalog",events)):
        for start in range(0,len(values),PAGE):
            save(kind+str(start//PAGE),values[start:start+PAGE])
    save("search", dict(stride=stride,page=PAGE,buckets=BUCKETS,
                        players=len(records),total=len(keys)))
