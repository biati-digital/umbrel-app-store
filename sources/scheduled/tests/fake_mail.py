from scheduler import Missing, Ambiguous, Problem, parse


class FakeServer:
    def __init__(self):
        self.boxes = {'Drafts': {}, 'Sent': {}}
        self.next_uid = 1
        self.rewrite = lambda raw: raw
        self.fail_delete = 0
        self.unread = set()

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

    def select(self, box, readonly=False):
        self.box(box)
        self.selected = box
        return 1

    def fetch(self, uid):
        return self.fetch_in(self.selected, uid)

    def mark_unread(self, uid):
        self.server.unread.add(uid)

    def ensure(self):
        self.server.boxes.setdefault('Scheduled', {})

    def append(self, box, raw, flags=None):
        self.box(box)[self.server.next_uid] = self.server.rewrite(raw)
        self.server.next_uid += 1

    def find(self, box, header, value, since=None, scan_all=False):
        return [(uid, raw) for uid, raw in self.box(box).items() if str(parse(raw).get(header, '')) == value]

    def with_header(self, box, header):
        out = []
        for uid, raw in list(self.box(box).items()):
            value = str(parse(raw).get(header, '')).strip()
            if value:
                out.append((uid, value, raw))
        return out

    def fetch_in(self, box, uid):
        if uid not in self.box(box):
            raise Missing('Message missing')
        return self.box(box)[uid]

    def delete_in(self, box, uid):
        if self.server.fail_delete:
            self.server.fail_delete -= 1
            raise Problem('Could not confirm removal')
        self.box(box).pop(uid, None)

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
