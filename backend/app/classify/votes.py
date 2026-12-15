"""按键分桶累计跨行投票。只解开一个桶，超出缓冲的部分随任务结束自动删除。"""
import io
import marshal
import os
import tempfile

_CHUNK = 8192


class Votes:
    def __init__(self):
        self.buffers = [bytearray() for _ in range(256)]
        self.parts = [[] for _ in self.buffers]
        self.file = None

    def add(self, key, app, amount, order):
        i = hash((key,)) & 255
        buf = self.buffers[i]
        buf.extend(marshal.dumps((key, app, amount, order), 2))
        if len(buf) >= _CHUNK:
            if self.file is None:
                # 系统临时目录可能是 tmpfs，优先使用数据盘。
                try:
                    self.file = tempfile.TemporaryFile(dir=os.environ.get("DATA_DIR", "data"))
                except OSError:
                    self.file = tempfile.TemporaryFile()
            self.parts[i].append((self.file.tell(), len(buf)))
            self.file.write(buf)
            buf.clear()

    def _chunks(self, i):
        for start, length in self.parts[i]:
            self.file.seek(start)
            yield self.file.read(length)
        yield self.buffers[i]
        self.buffers[i].clear()

    def winners(self):
        for i in range(len(self.buffers)):
            votes = {}
            for chunk in self._chunks(i):
                f = io.BytesIO(chunk)
                while f.tell() < len(chunk):
                    key, app, amount, order = marshal.load(f)
                    if key not in votes:
                        votes[key] = (order, {})
                    per = votes[key][1]
                    per[app] = per.get(app, 0) + amount
            for key, (order, per) in votes.items():
                yield key, max(per, key=per.get), sum(per.values()), order

    def close(self):
        if self.file is not None:
            self.file.close()
