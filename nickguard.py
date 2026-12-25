# nickguard.py - modul ZNC (modpython) untuk identify ulang otomatis dan
# merebut kembali nick setelah services terputus/tersambung (Guest12345).
#
# Password hanya dikirim ke services yang terverifikasi:
#   - alamat "nick@server" (DALnet, QuakeNet, Undernet) dirutekan oleh server;
#   - alamat biasa ("NickServ") dicek dulu host-nya terhadap mask tepercaya.

import fnmatch
import re
import time

import znc

ANOPE = ['GHOST {nick} {pass}', 'RELEASE {nick} {pass}']
ATHEME = ['REGAIN {nick} {pass}']
IDENTIFY = 'IDENTIFY {nick} {pass}'

# service: tujuan pesan; masks: pengirim yang dipercaya;
# recover: perintah jika nick sedang dipakai atau ditahan services.
PRESETS = {
    'dalnet': dict(service='NickServ@services.dal.net',
                   masks=['NickServ!service@dal.net',
                          'NickServ!service@*.dal.net'],
                   identify=IDENTIFY, recover=ANOPE),
    'quakenet': dict(service='Q@CServe.quakenet.org',
                     masks=['Q!TheQBot@CServe.quakenet.org'],
                     identify='AUTH {account} {pass}', recover=[]),
    'undernet': dict(service='X@channels.undernet.org',
                     masks=['X!cservice@undernet.org'],
                     identify='LOGIN {account} {pass}', recover=[]),
    'libera': dict(service='NickServ',
                   masks=['NickServ!NickServ@services.libera.chat'],
                   identify=IDENTIFY, recover=ATHEME),
    'oftc': dict(service='NickServ',
                 masks=['NickServ!services@services.oftc.net'],
                 identify='IDENTIFY {pass} {nick}', recover=ATHEME),
    'rizon': dict(service='NickServ', masks=['NickServ!service@rizon.net'],
                  identify=IDENTIFY, recover=ANOPE),
    # Network lain: mask wajib dipercayai dulu lewat TrustMask.
    'generic': dict(service='NickServ', masks=[],
                    identify=IDENTIFY, recover=ANOPE),
    # Tanpa services (EFnet, IRCnet): hanya merebut nick dengan NICK.
    'none': dict(service='', masks=[], identify='', recover=[]),
}
DETECT = [('dalnet', 'dalnet'), ('dal.net', 'dalnet'), ('quakenet', 'quakenet'),
          ('undernet', 'undernet'), ('libera', 'libera'), ('oftc', 'oftc'),
          ('rizon', 'rizon'), ('efnet', 'none'), ('ircnet', 'none')]

RE_FORMAT = re.compile(r'\x03\d{0,2}(,\d{1,2})?|[\x00-\x1f]')
RE_FAIL = re.compile(
    r"(incorrect|invalid|wrong|bad) (password|account|username)|"
    r"password (is )?(incorrect|invalid|mismatch)|authentication failed|"
    r"access denied|(isn't|is not|not) (a )?registered", re.I)
RE_OK = re.compile(
    r"password accepted|(you are|you're) (now |already |successfully )+"
    r"(identified|recognized|logged in|authenticated)|"
    r"(auth'?d|identified|authenticated) successfully|"
    r"successfully (identified|authenticated)|"
    r"authentication successful|already (identified|logged in|authed|auth'd)",
    re.I)
RE_REQUEST = re.compile(
    r"\bidentify\b|nick(name)? is (already )?(registered|owned|protected)|"
    r"owned by someone else|choose (a |another )?(different )?nick", re.I)

TICK = 2            # detik antar pemeriksaan
IDENT_GAP = 5       # jeda minimal antar identify
NICK_DELAY = 4      # jeda sebelum NICK, memberi waktu services memproses
BACKOFF_MAX = 300   # jeda percobaan terlama
IDENT_TRIES = 8     # batas identify tanpa jawaban ketika nick sudah benar
MAX_FAILS = 2       # berhenti setelah password ditolak sebanyak ini


def fold(s):
    return s.lower().translate(str.maketrans('[]\\~', '{}|^'))


def mask_match(mask, prefix):
    # Hanya * dan ? yang berlaku sebagai wildcard.
    return fnmatch.fnmatchcase(prefix.lower(),
                               mask.lower().replace('[', '[[]'))


def parse(line):
    """Mengurai baris IRC menjadi (prefix, command, params)."""
    if line.startswith('@'):
        line = line.partition(' ')[2].lstrip()
    prefix = ''
    if line.startswith(':'):
        prefix, _, line = line[1:].partition(' ')
    head, sep, trail = line.partition(' :')
    params = head.split()
    if sep:
        params.append(trail)
    if not params:
        return prefix, '', []
    return prefix, params[0].upper(), params[1:]


class NickGuardTimer(znc.Timer):
    def RunJob(self):
        self.GetModule().tick()


class nickguard(znc.Module):
    description = 'Identify ulang otomatis dan merebut kembali nick dari Guest'
    module_types = [znc.CModInfo.NetworkModule]

    def OnLoad(self, args, message):
        self.reset()
        self.need_ident = True
        self.CreateTimer(NickGuardTimer, interval=TICK, cycles=0,
                         label='nickguard', description='Pemeriksa nick')
        return True

    def reset(self):
        self.logged_in = False
        self.need_ident = False
        self.paused = False      # pengguna sengaja memakai nick lain
        self.user_nick = ''      # nick yang terakhir diminta pengguna
        self.tries = 0
        self.fails = 0
        self.next_try = 0
        self.last_ident = 0
        self.nick_at = 0         # jadwal pengiriman NICK
        self.nick_sent = 0       # waktu NICK terakhir dari modul
        self.recovered = False   # recover sudah dikirim di percobaan ini
        self.queue = []          # perintah berisi password, menunggu verifikasi
        self.userhost_sent = 0
        self.warned = set()

    # --- pengaturan ---------------------------------------------------------

    def get(self, key, default=''):
        return self.nv[key] if key in self.nv else default

    def preset_name(self):
        name = self.get('network')
        if name in PRESETS:
            return name
        net = self.GetNetwork()
        sock = net.GetIRCSock()
        hints = [sock.GetISupport('NETWORK', '')] if sock else []
        hints.append(net.GetIRCServer())
        for hint in hints:
            for key, preset in DETECT:
                if key in hint.lower():
                    return preset
        return 'generic'

    def config(self):
        c = dict(PRESETS[self.preset_name()])
        c['service'] = self.get('service', c['service'])
        c['identify'] = self.get('identify', c['identify'])
        if 'recover' in self.nv:
            c['recover'] = [x.strip() for x in self.get('recover').split('|')
                            if x.strip()]
        c['masks'] = c['masks'] + self.get('masks').split()
        return c

    def want(self):
        return self.get('nick') or self.GetNetwork().GetNick()

    def current(self):
        return self.GetNetwork().GetIRCNick().GetNick()

    def nick_ok(self):
        return fold(self.current()) == fold(self.want())

    def fill(self, template):
        values = {'nick': self.want(), 'pass': self.get('password'),
                  'account': self.get('account') or self.want()}
        return re.sub(r'\{(nick|pass|account)\}',
                      lambda m: values[m.group(1)], template)

    def online(self):
        return self.GetNetwork().IsIRCConnected()

    def can_auth(self, c):
        return bool(self.get('password') and c['service'] and c['identify']
                    and self.fails < MAX_FAILS)

    # --- pengiriman ---------------------------------------------------------

    def send_service(self, commands, verified=False):
        c = self.config()
        if not c['service'] or not commands:
            return
        if '@' in c['service'] or verified:
            for cmd in commands:
                self.PutIRC('PRIVMSG {} :{}'.format(c['service'],
                                                    self.fill(cmd)))
        elif c['masks']:
            # Pastikan pemilik nick services memang services asli.
            self.queue = commands
            self.userhost_sent = time.time()
            self.PutIRC('USERHOST ' + c['service'])

    def send_identify(self, verified=False):
        c = self.config()
        if self.can_auth(c):
            self.last_ident = time.time()
            self.send_service([c['identify']], verified)

    def send_nick(self):
        self.nick_at = 0
        self.nick_sent = time.time()
        self.PutIRC('NICK ' + self.want())

    def tick(self):
        if not self.online():
            return
        now = time.time()
        ok = self.nick_ok()
        if self.nick_at and now >= self.nick_at:
            if ok or self.paused:
                self.nick_at = 0
            else:
                self.send_nick()
        if self.paused or now < self.next_try:
            return
        auth = self.need_ident and self.can_auth(self.config())
        if ok and (not auth or self.tries >= IDENT_TRIES):
            return
        self.tries += 1
        self.recovered = False
        self.next_try = now + min(BACKOFF_MAX, 15 * 2 ** min(self.tries - 1, 5))
        if auth:
            self.send_identify()
        if not ok:
            self.nick_at = now + (NICK_DELAY if auth else 0)

    def retry_now(self):
        self.tries = 0
        self.next_try = 0

    # --- kejadian dari server -----------------------------------------------

    def OnIRCConnected(self):
        logged_in = self.logged_in      # SASL selesai sebelum 001
        self.reset()
        self.logged_in = logged_in
        self.need_ident = not logged_in
        self.next_try = time.time() + 5

    def OnIRCDisconnected(self):
        self.reset()

    def OnRaw(self, line):
        prefix, cmd, params = parse(line.s)
        if cmd == 'NOTICE' or cmd == 'PRIVMSG':
            if len(params) > 1 and fold(params[0]) == fold(self.current()):
                self.on_message(prefix, params[1])
        elif cmd == 'NICK' and params:
            if fold(prefix.split('!')[0]) == fold(self.current()):
                self.on_own_nick(params[0])
        elif cmd == '900':
            self.on_logged_in()
        elif cmd == '302':
            return self.on_userhost(params)
        elif cmd in ('432', '433', '437') and len(params) > 1:
            return self.on_nick_refused(params[1])
        return znc.CONTINUE

    def on_message(self, prefix, text):
        c = self.config()
        nick = prefix.split('!')[0]
        if not c['service'] or \
                fold(nick) != fold(c['service'].split('@')[0]):
            return
        text = RE_FORMAT.sub('', text)
        if not any(mask_match(m, prefix) for m in c['masks']):
            if RE_REQUEST.search(text) and prefix not in self.warned:
                self.warned.add(prefix)
                self.PutModule(
                    'Permintaan identify dari {0} diabaikan karena host-nya '
                    'belum dipercaya. Jika itu services asli, ketik: '
                    'TrustMask {0}'.format(prefix))
            return
        now = time.time()
        if RE_FAIL.search(text):
            if self.last_ident and now - self.last_ident < 30:
                self.last_ident = 0
                self.fails += 1
                if self.fails >= MAX_FAILS:
                    self.PutModule('Identify ditolak: "{}". Berhenti mencoba; '
                                   'perbaiki dengan SetPassword atau '
                                   'SetAccount.'.format(text))
        elif RE_OK.search(text):
            self.on_logged_in()
        elif RE_REQUEST.search(text):
            self.logged_in = False
            self.need_ident = True
            self.tries = 0
            if self.paused:
                return
            if now - self.last_ident >= IDENT_GAP:
                self.next_try = now + 15
                self.send_identify(verified=True)
                if not self.nick_ok():
                    self.nick_at = now + NICK_DELAY
            else:
                self.next_try = self.last_ident + IDENT_GAP

    def on_logged_in(self):
        self.logged_in = True
        self.need_ident = False
        self.fails = 0
        if self.online() and not self.paused and not self.nick_ok():
            self.send_nick()

    def on_own_nick(self, new):
        if fold(new) == fold(self.want()):
            if not self.nick_ok():
                self.PutModule('Nick kembali menjadi {}.'.format(new))
            self.paused = False
            self.nick_at = 0
            self.retry_now()
            self.next_try = time.time() + IDENT_GAP
        elif self.user_nick and fold(new) == fold(self.user_nick):
            self.paused = True
            self.PutModule('Anda mengganti nick menjadi {}; penjagaan dijeda. '
                           'Ketik Resume untuk melanjutkan.'.format(new))
        elif not self.paused:
            self.PutModule('Nick diganti paksa menjadi {}; mencoba merebut '
                           'kembali {}.'.format(new, self.want()))
            self.logged_in = False
            self.need_ident = True
            self.tries = 0
            self.next_try = time.time() + 2
        self.user_nick = ''

    def on_userhost(self, params):
        if not self.userhost_sent or time.time() - self.userhost_sent > 30:
            return znc.CONTINUE
        self.userhost_sent = 0
        commands, self.queue = self.queue, []
        c = self.config()
        for entry in (params[-1].split() if len(params) > 1 else []):
            nick, sep, host = entry.partition('=')
            prefix = '{}!{}'.format(nick.rstrip('*'), host[1:])
            if sep and any(mask_match(m, prefix) for m in c['masks']):
                self.send_service(commands, verified=True)
                break
        return znc.HALT

    def on_nick_refused(self, nick):
        ours = self.nick_sent and time.time() - self.nick_sent < 15
        if not self.online() or not ours or fold(nick) != fold(self.want()):
            return znc.CONTINUE
        self.nick_sent = 0
        c = self.config()
        if not self.recovered and c['recover'] and self.can_auth(c):
            self.recovered = True
            self.send_service(c['recover'])
            self.nick_at = time.time() + NICK_DELAY
        return znc.HALT

    def OnUserRaw(self, line):
        _, cmd, params = parse(line.s)
        if cmd == 'NICK' and params:
            self.user_nick = params[0]
        return znc.CONTINUE

    # --- perintah pengguna --------------------------------------------------

    HELP = [
        ('SetPassword <password>', 'Password NickServ/Q/X'),
        ('SetNick <nick>', 'Nick yang dijaga (bawaan: nick di ZNC)'),
        ('SetAccount <akun>', 'Akun Q/X jika berbeda dari nick'),
        ('SetNetwork <nama|auto>', 'Preset: ' + ', '.join(PRESETS)),
        ('TrustMask <nick!ident@host>', 'Percayai services di network lain'),
        ('ClearMasks', 'Hapus semua mask tambahan'),
        ('SetService <tujuan|auto>', 'Tujuan pesan, misalnya NickServ'),
        ('SetIdentify <format|auto>', 'Misalnya: IDENTIFY {nick} {pass}'),
        ('SetRecover <a | b|auto>', 'Misalnya: GHOST {nick} {pass}'),
        ('Status', 'Tampilkan pengaturan dan keadaan'),
        ('Regain', 'Identify dan rebut nick sekarang'),
        ('Pause / Resume', 'Jeda atau lanjutkan penjagaan'),
    ]

    def OnModCommand(self, command):
        cmd, _, arg = str(command).strip().partition(' ')
        cmd, arg = cmd.lower(), arg.strip()
        simple = {'setnick': 'nick', 'setaccount': 'account',
                  'setservice': 'service', 'setidentify': 'identify',
                  'setrecover': 'recover', 'setnetwork': 'network',
                  'setpassword': 'password'}
        if cmd in simple:
            key = simple[cmd]
            if not arg:
                self.PutModule('Nilai kosong. Ketik Help untuk contoh.')
                return
            if key == 'network':
                arg = arg.lower()
                if arg != 'auto' and arg not in PRESETS:
                    self.PutModule('Pilihan: auto, ' + ', '.join(PRESETS))
                    return
            if arg.lower() == 'auto' and key != 'password':
                if key in self.nv:
                    del self.nv[key]
            else:
                self.nv[key] = arg
            self.fails = 0
            self.need_ident = not self.logged_in
            self.retry_now()
            self.PutModule('Tersimpan.')
        elif cmd == 'trustmask':
            if not re.match(r'^[^\s!@*?]+![^\s!@]+@[^\s!@]*[^\s!@*?.]'
                            r'[^\s!@]*$', arg):
                self.PutModule('Format: TrustMask NickServ!ident@host')
                return
            masks = self.get('masks').split()
            if arg not in masks:
                self.nv['masks'] = ' '.join(masks + [arg])
            self.need_ident = not self.logged_in
            self.retry_now()
            self.PutModule('Dipercaya: ' + arg)
        elif cmd == 'clearmasks':
            self.nv['masks'] = ''
            self.PutModule('Mask tambahan dihapus.')
        elif cmd == 'status':
            self.show_status()
        elif cmd in ('regain', 'resume'):
            self.paused = False
            self.fails = 0
            self.need_ident = cmd == 'regain' or not self.logged_in
            self.retry_now()
            self.PutModule('Penjagaan aktif.')
        elif cmd == 'pause':
            self.paused = True
            self.nick_at = 0
            self.PutModule('Penjagaan dijeda.')
        else:
            for usage, text in self.HELP:
                self.PutModule('{} - {}'.format(usage, text))

    def show_status(self):
        c = self.config()
        for key, value in [
                ('Preset', self.preset_name()),
                ('Nick', '{} (sekarang: {})'.format(self.want(),
                                                    self.current() or '-')),
                ('Password', 'ada' if self.get('password') else 'BELUM DIISI'),
                ('Services', c['service'] or '-'),
                ('Mask tepercaya', ' '.join(c['masks']) or
                 'BELUM ADA (pakai TrustMask)'),
                ('Identify', c['identify'] or '-'),
                ('Recover', ' | '.join(c['recover']) or '-'),
                ('Sudah login', 'ya' if self.logged_in else 'belum terdeteksi'),
                ('Penjagaan', 'dijeda' if self.paused else
                 'berhenti, identify ditolak' if self.fails >= MAX_FAILS
                 else 'aktif')]:
            self.PutModule('{}: {}'.format(key, value))
