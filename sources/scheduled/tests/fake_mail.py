from scheduler import Missing, Ambiguous, Problem, parse


class FakeServer:
    def __init__(self):
        self.boxes = {'Drafts': {}, 'Sent': {}}
        self.next_uid = 1
        self.rewrite = lambda raw: raw

    def mail(self, account):
        return FakeMail(self)


class FakeMail:
    def __init__(self, server):
        self.server = server

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def box(self, name):
        if name not in self.server.boxes:
            raise Problem('IMAP operation failed')
        return self.server.boxes[name]

    def ensure(self):
        self.server.boxes.setdefault('Scheduled', {})

    def append(self, box, raw, flags=None):
        self.box(box)[self.server.next_uid] = self.server.rewrite(raw)
        self.server.next_uid += 1

    def find(self, box, header, value, since=None, scan_all=False):
        return [(uid, raw) for uid, raw in self.box(box).items() if str(parse(raw).get(header, '')) == value]

    def scheduled(self, sid):
        rows = self.find('Scheduled', 'X-Umbrel-Scheduled-ID', sid) if 'Scheduled' in self.server.boxes else []
        if not rows:
            raise Missing('No longer in Scheduled')
        if len(rows) != 1:
            raise Ambiguous('Multiple scheduled copies')
        return rows[0]

    def delete(self, uid):
        for box in self.server.boxes.values():
            box.pop(uid, None)
