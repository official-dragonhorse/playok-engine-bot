"""PlayOK table session driven through a headless Chromium (Playwright).

The real PlayOK page is used as the client: every action (taking a seat,
pressing START, moving, chatting) goes through the page's own PlayOK
WebSocket — no screen capture, no mouse cursor, no OS automation.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

from playwright.sync_api import sync_playwright

log = logging.getLogger("playok")

URL = "https://www.playok.com/en/makruk/"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

READ_JS = r"""
(function () {
  var bcont = document.querySelector('.bcont');
  var out = {ok:false, hasTable:false, pieces:[], players:[], status:'',
             title:'', start:null, chatInput:null, brect:null};
  var ttl = document.querySelector('.ttlcont');
  out.title = ttl ? ttl.innerText.trim() : '';
  out.hasTable = /table\s*#\d+/.test(out.title);
  out.app = !!document.querySelector('#appcont');
  if (!bcont || !bcont.clientWidth) return JSON.stringify(out);
  var W=bcont.clientWidth, H=bcont.clientHeight;
  var cell=Math.min(0.92*W/8, 0.9*H/8), gx=Math.floor((W-8*cell)/2), gy=Math.floor((H-8*cell)/2);
  var rect=bcont.getBoundingClientRect();
  var srcToIdx={}; if(window.k2img) Object.keys(window.k2img).forEach(function(k){srcToIdx[window.k2img[k]]=parseInt(k,10);});
  var pieces=[];
  bcont.querySelectorAll('img').forEach(function(img){
    if (img.width<10) return; var cs=getComputedStyle(img);
    if (cs.display==='none'||cs.visibility==='hidden'||parseFloat(cs.opacity)===0) return;
    var left=parseInt(img.style.left)||0, top=parseInt(img.style.top)||0;
    var dcol=Math.round((left-gx)/cell), drow=Math.round((top-gy)/cell);
    if(dcol<0||dcol>7||drow<0||drow>7) return;
    var idx=srcToIdx[img.src]; if(idx===undefined) return;
    pieces.push({c:dcol,r:drow,i:idx});
  });
  var players=[];
  var tpl=document.querySelector('.tplcont');
  if(tpl){ [...tpl.children].forEach(function(blk){
    var nameEl=blk.querySelector('.nowrel');
    var sw=blk.querySelector('div[style*="width: 7px"]');
    var arrow=blk.querySelector('div[style*="border-top"]');
    var clockEl=blk.querySelector('.tplext');
    players.push({name:nameEl?nameEl.textContent.trim():'', swatch:sw?getComputedStyle(sw).backgroundColor:'',
      toMove: arrow?getComputedStyle(arrow).visibility!=='hidden':false, clock:clockEl?clockEl.innerText.trim():''});
  });}
  var stat=document.querySelector('.tstatlabl');
  out.status = stat ? stat.innerText.trim() : '';
  var start=null;
  document.querySelectorAll('button').forEach(function(b){
    var t=(b.innerText||'').trim().toLowerCase(); var r=b.getBoundingClientRect(); var cs=getComputedStyle(b);
    if(/^start/.test(t) && r.width>2 && r.height>2 && cs.display!=='none' && cs.visibility!=='hidden' && !b.disabled){
      start={x:r.left+r.width/2, y:r.top+r.height/2, t:b.innerText, cls:b.className};
    }
  });
  var ci=null;
  var inp=document.querySelector('.tcrdcont input[type=text]');
  if(inp){var r=inp.getBoundingClientRect(); ci={x:r.left+r.width/2,y:r.top+r.height/2,w:r.width,h:r.height};}
  out.ok=true; out.W=W; out.H=H; out.cell=cell; out.gx=gx; out.gy=gy;
  out.brect={x:rect.left,y:rect.top,w:rect.width,h:rect.height};
  out.pieces=pieces; out.players=players; out.start=start; out.chatInput=ci;
  return JSON.stringify(out);
})()
"""

SIT_JS = r"""
(function(){
  var out=[];
  document.querySelectorAll('button.butsit').forEach(function(b){
    if (b.disabled) return;
    var r=b.getBoundingClientRect(); var cs=getComputedStyle(b);
    if (r.width<2 || r.height<2 || cs.display==='none' || cs.visibility==='hidden') return;
    var col=b.closest('.tplcont > div');
    var idx=-1;
    if(col){ var all=[...document.querySelectorAll('.tplcont > div')]; idx=all.indexOf(col); }
    out.push({i:idx, x:r.left+r.width/2, y:r.top+r.height/2});
  });
  return JSON.stringify(out);
})()
"""

CHAT_READ_JS = r"""
(function(){
  var cont=document.querySelector('.tcrdcont');
  if(!cont) return JSON.stringify([]);
  var t=cont.querySelector('.tind');
  if(!t) return JSON.stringify([]);
  var log=t.parentElement;
  var out=[];
  [...log.children].forEach(function(d){
    var b=d.querySelector('b');
    var txt=(d.innerText||'').trim();
    if(!txt) return;
    out.push({sender: b?b.innerText.trim():'', text: txt,
              cls: d.className||''});
  });
  return JSON.stringify(out);
})()
"""



# The table's settings panel (chat/history/users/settings tabs in the table
# view) has two selects:
#   * "ttype": public / 1200+ / 1350+ / ... / private  (visibility + rating limit)
#   * "tg"   : 3 / 5 / 7 / 10 / 15 / 20 / 30           (time control, minutes)
# They are enabled only for the player who controls the table (its creator /
# owner); for everybody else they show the table's real values but are
# disabled.  Changing a select and firing "change" is exactly what PlayOK's
# own UI does (it sends [82, tableId, value] with the option name).
OPTIONS_READ_JS = r"""
(tid) => {
  const out = {ok: false, tg: null, ttype: null, tg_enabled: false,
               ttype_enabled: false, row_time: null, players: []};
  const texts = (el) => [...el.options].map(o => o.text);
  const sels = [...document.querySelectorAll('select')];
  let tt = null, tg = null;
  for (const el of sels) {
    const t = texts(el);
    if (!tt && t.includes('public') && t.includes('private')) tt = el;
    if (!tg && t.includes('3') && t.includes('10') && t.includes('30') && t.length <= 10) tg = el;
  }
  if (tt) {
    out.ttype = tt.options[tt.selectedIndex] ? tt.options[tt.selectedIndex].text : null;
    out.ttype_enabled = !tt.disabled;
  }
  if (tg) {
    out.tg = tg.options[tg.selectedIndex] ? tg.options[tg.selectedIndex].text : null;
    out.tg_enabled = !tg.disabled;
  }
  out.ok = !!(tt && tg);
  if (tid) {
    // the room list is still in the page DOM (hidden) and stays live: its
    // row for our table has the server-side time control and player ratings
    for (const a of document.querySelectorAll('a')) {
      const tn = a.querySelector('.tnum');
      if (!tn || tn.innerText.trim() !== '#' + tid) continue;
      const tp = a.querySelector('.tpar1');
      if (tp) out.row_time = tp.innerText.trim();
      for (const cell of a.querySelectorAll('.tplbl > div')) {
        const rn = cell.querySelector('.tplrn');
        const rating = rn ? rn.innerText.trim() : '';
        const full = (cell.innerText || '').replace(/\s+/g, ' ').trim();
        const name = (rating && full.slice(-rating.length) === rating)
          ? full.slice(0, -rating.length).trim() : full;
        if (!name || name === '\u2013' || /^\d+m$/.test(name)) continue;
        out.players.push({name: name, rating: rating});
        if (out.players.length >= 4) break;
      }
      break;
    }
  }
  return JSON.stringify(out);
}
"""

OPTIONS_SET_JS = r"""
([which, text]) => {
  const texts = (el) => [...el.options].map(o => o.text);
  const sels = [...document.querySelectorAll('select')];
  let el = null;
  for (const x of sels) {
    const t = texts(x);
    if (which === 'ttype') {
      if (t.includes('public') && t.includes('private')) { el = x; break; }
    } else if (t.includes('3') && t.includes('10') && t.includes('30') && t.length <= 10) {
      el = x; break;
    }
  }
  if (!el) return 'no-select';
  let i = -1;
  for (let k = 0; k < el.options.length; k++) {
    if (el.options[k].text === text) { i = k; break; }
  }
  if (i < 0) return 'no-option';
  el.selectedIndex = i;
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return 'ok';
}
"""

ROOM_JS = r"""
(function(){
  var out = {room: null, tables: []};
  var s = document.querySelector('select.selcsl');
  if (s && s.selectedIndex >= 0 && s.options[s.selectedIndex]) {
    var m = /^#(\d+)/.exec(s.options[s.selectedIndex].text || '');
    if (m) out.room = m[1];
  }
  if (out.room === null) {
    var m2 = /new game table #(\d+)/.exec(document.body.innerText || '');
    if (m2) out.room = m2[1];
  }
  [...document.querySelectorAll('a')].forEach(function(a){
    var mm = /^#(\d+)/.exec((a.innerText || '').trim());
    if (mm) out.tables.push(mm[1]);
  });
  return JSON.stringify(out);
})()
"""


def _process_table() -> Dict[int, Tuple[int, str]]:
    """pid -> (ppid, cmdline) for every visible process."""
    entries: Dict[int, Tuple[int, str]] = {}
    if os.path.isdir("/proc"):
        try:
            for name in os.listdir("/proc"):
                if not name.isdigit():
                    continue
                try:
                    with open("/proc/%s/stat" % name, "rb") as fh:
                        raw = fh.read().decode("utf-8", "replace")
                    rest = raw[raw.rfind(")") + 2:].split()
                    ppid = int(rest[1])
                    with open("/proc/%s/cmdline" % name, "rb") as fh:
                        cmd = (fh.read().decode("utf-8", "replace")
                               .replace("\0", " ").strip())
                    entries[int(name)] = (ppid, cmd)
                except Exception:
                    continue
            return entries
        except Exception:
            pass
    try:
        out = subprocess.run(["ps", "-eo", "pid=,ppid=,command="],
                             capture_output=True, text=True, timeout=8).stdout
    except Exception:
        return entries
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        entries[int(parts[0])] = (int(parts[1]),
                                  parts[2] if len(parts) > 2 else "")
    return entries


def kill_browser_processes(exclude: Tuple[str, ...] = ()) -> int:
    """SIGKILL the Chromium / Playwright-driver processes below this process.

    Called by the bot's watchdog when a Playwright call hangs: killing the
    browser makes the pending call fail immediately, so the main loop can
    reconnect with a fresh browser and page.  UCI engine processes are left
    alone.
    """
    me = os.getpid()
    table = _process_table()
    kids: Dict[int, List[int]] = {}
    for pid, (ppid, _cmd) in table.items():
        kids.setdefault(ppid, []).append(pid)
    desc: List[int] = []
    stack = list(kids.get(me, []))
    while stack:
        pid = stack.pop()
        desc.append(pid)
        stack.extend(kids.get(pid, []))
    tokens = ("chrom", "headless_shell", "playwright", "run-driver")
    ex = [e.lower() for e in exclude if e]
    killed = 0
    for pid in desc:
        cmd = (table.get(pid, (0, ""))[1] or "").lower()
        if not cmd or not any(t in cmd for t in tokens):
            continue
        if any(e in cmd for e in ex):
            continue
        try:
            os.kill(pid, signal.SIGKILL)
            killed += 1
        except Exception:
            pass
    return killed


class LoginError(RuntimeError):
    """Raised when the PlayOK account login fails (fatal, do not retry)."""


class PlayOKSession:
    def __init__(self, cfg):
        self.cfg = cfg
        self._pw = None
        self.browser = None
        self.ctx = None
        self.lobby = None
        self.game = None
        self.table_id = str(cfg.table_id).lstrip("#")
        self.allow_create = bool(getattr(cfg, "create_table_if_missing", False))
        # set by the bot for NEW_TABLE mode: create a fresh table at start
        self.force_create = False
        self.room_hint = ""
        # Optional callable set by the bot: called while we wait in polling
        # loops so the stall watchdog knows we are still making progress.
        self.keepalive = None

    def _beat(self):
        cb = self.keepalive
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    # ── lifecycle ────────────────────────────────────────────────────
    def start(self):
        self._beat()
        self._pw = sync_playwright().start()
        kwargs = {"headless": bool(self.cfg.headless)}
        exe = (self.cfg.browser_executable or "").strip()
        if exe:
            kwargs["executable_path"] = exe
        self.browser = self._pw.chromium.launch(
            args=["--no-sandbox", "--disable-dev-shm-usage",
                  "--disable-blink-features=AutomationControlled"],
            **kwargs)
        self.ctx = self.browser.new_context(
            viewport={"width": int(self.cfg.viewport_width),
                      "height": int(self.cfg.viewport_height)},
            user_agent=UA, locale="en-US")
        self.ctx.set_default_timeout(6000)
        self._beat()
        self._enter_room()
        if self.force_create:
            self.force_create = False
            self.open_new_table(self.room_hint)
        else:
            self.open_table(self.table_id, allow_create=self.allow_create)

    def close(self):
        try:
            if self.browser:
                self.browser.close()
        except Exception:
            pass
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self.browser = None
        self._pw = None
        self.game = None

    ROOM_READY_JS = (
        "!!(document.querySelector('select.selcsl') && "
        "document.querySelectorAll('a').length > 3 && "
        "document.querySelector('#appcont'))")

    def _room_ready(self) -> bool:
        try:
            return bool(self.game.evaluate(self.ROOM_READY_JS))
        except Exception:
            return False

    def _wait_room_ready(self, timeout: float = 40.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            self._beat()
            if self._room_ready():
                return True
            time.sleep(0.5)
        return False

    def _page_summary(self) -> str:
        try:
            title = self.game.title()
            body = (self.game.evaluate("document.body.innerText") or "")
            return f"title={title!r} body={body[:160]!r}"
        except Exception as e:
            return f"<unavailable: {e}>"

    def _enter_room(self):
        cfg = self.cfg
        if cfg.username and cfg.password:
            self._login()
            return
        if getattr(cfg, "allow_guest", False):
            self._guest()
            return
        raise LoginError(
            "PLAYOK_USER and PLAYOK_PASS must be set — the bot now sits with "
            "a PlayOK account login (set ALLOW_GUEST=true only if you really "
            "want guest mode)")

    def _login(self):
        page = self.ctx.new_page()
        self.lobby = page
        log.info("logging in as %s", self.cfg.username)
        # These cookies normally make the page after a successful login land
        # straight in the Makruk room.
        try:
            self.ctx.add_cookies([
                {"name": "kbexp", "value": "0", "domain": ".playok.com", "path": "/"},
                {"name": "kbeta", "value": "mk", "domain": ".playok.com", "path": "/"},
            ])
        except Exception:
            pass
        page.goto(URL, timeout=45000)
        self._beat()
        page.wait_for_selector("input[name='username']", state="attached",
                               timeout=40000)
        if not page.locator("input[name='username']").first.is_visible():
            try:
                page.locator("button:has-text('LOG IN')").first.click()
            except Exception:
                pass
        page.wait_for_selector("input[name='username']", state="visible",
                               timeout=10000)
        page.fill("input[name='username']", self.cfg.username)
        page.fill("input[name='pw']", self.cfg.password)
        try:
            page.locator("button:has-text('log in >')").first.click(timeout=5000)
        except Exception:
            page.locator("form[name='f']").first.evaluate("f => f.submit()")
        page.wait_for_load_state("domcontentloaded")
        time.sleep(2.5)

        self.game = page
        low = ""
        try:
            low = (page.inner_text("body") or "").lower()
        except Exception:
            pass
        if "wrong username or password" in low or "invalid password" in low \
                or "incorrect" in low and "password" in low:
            raise LoginError("PlayOK login failed: wrong username or password")
        if "captcha" in low or "recaptcha" in low:
            raise LoginError("PlayOK login needs a captcha — cannot log in "
                             "automatically: " + self._page_summary())
        log.info("login submitted: %s", self._page_summary())

        if self._wait_room_ready(10):
            log.info("room ready (logged in as %s)", self.cfg.username)
            return

        # Logged in, but the page is a lobby: load the room page (the session
        # cookie is in this browser context, so the server recognises us).
        try:
            page.goto(URL, timeout=45000)
            self._beat()
            if self._wait_room_ready(30):
                log.info("room ready (logged in as %s)", self.cfg.username)
                return
        except Exception as e:
            log.debug("room reload failed: %s", e)

        # Some accounts get a lobby with a "play/enter" button; try it.
        for label in ("PLAY", "ENTER", "ROOM", "START"):
            try:
                loc = page.locator(
                    f"button:has-text('{label}'), a:has-text('{label}')")
                if loc.count() == 0:
                    continue
                try:
                    with self.ctx.expect_page(timeout=8000) as info:
                        loc.first.click(timeout=5000)
                    self.game = info.value
                    self.game.wait_for_load_state("domcontentloaded")
                except Exception:
                    self.game = page
                if self._wait_room_ready(15):
                    log.info("room ready (logged in as %s)", self.cfg.username)
                    return
            except Exception:
                continue

        raise LoginError("logged in but the Makruk room did not open: "
                         + self._page_summary())

    def _guest(self):
        # 1) Cookie method: no popup required, reliable in headless containers.
        log.info("entering PlayOK as guest (cookie)")
        try:
            self.ctx.add_cookies([
                {"name": "kguest", "value": "1", "domain": ".playok.com", "path": "/"},
                {"name": "kbexp", "value": "0", "domain": ".playok.com", "path": "/"},
                {"name": "kbeta", "value": "mk", "domain": ".playok.com", "path": "/"},
            ])
            self.game = self.ctx.new_page()
            self.game.goto(URL, timeout=45000)
            self._beat()
            if self._wait_room_ready(35):
                log.info("room ready (guest)")
                time.sleep(0.8)
                return
            log.warning("room app did not load with the guest cookie: %s",
                        self._page_summary())
        except Exception as e:
            log.warning("guest cookie login failed: %s", e)

        # 2) Classic GUEST button + popup.
        log.info("entering PlayOK as guest (GUEST button)")
        try:
            page = self.ctx.new_page()
            page.goto(URL, timeout=45000)
            self._beat()
            page.wait_for_selector("text=GUEST", timeout=40000)
            with self.ctx.expect_page(timeout=20000) as info:
                page.locator("button:has-text('GUEST'), a:has-text('GUEST')").first.click()
            self.game = info.value
            self.game.wait_for_load_state("domcontentloaded")
            if self._wait_room_ready(35):
                log.info("room ready (guest popup)")
                time.sleep(0.8)
                return
            log.warning("guest popup did not reach the room: %s",
                        self._page_summary())
        except Exception as e:
            log.warning("guest popup login failed: %s", e)

    # ── table ────────────────────────────────────────────────────────
    def room_info(self) -> dict:
        try:
            raw = self.game.evaluate(ROOM_JS)
            data = json.loads(raw) if isinstance(raw, str) else raw
            return data or {}
        except Exception:
            return {}

    def _switch_room(self, room: str) -> bool:
        """Change to the PlayOK room (e.g. 100 = chiangmai) via its selector."""
        try:
            res = self.game.evaluate("""
            (room) => {
              var s = document.querySelector('select.selcsl');
              if (!s) return 'no-select';
              var cur = s.options[s.selectedIndex];
              if (cur && (cur.text || '').indexOf('#' + room) === 0) return 'already';
              var opt = [...s.options].find(o => (o.text || '').indexOf('#' + room) === 0);
              if (!opt) return 'no-option';
              s.value = opt.value;
              s.dispatchEvent(new Event('change', {bubbles: true}));
              return 'switched';
            }
            """, room)
            log.info("switch room #%s -> %s", room, res)
            if res in ("switched", "already"):
                end = time.time() + 4
                while time.time() < end:
                    self._beat()
                    if str(self.room_info().get("room") or "") == str(room):
                        return True
                    time.sleep(0.3)
                return res == "switched"
        except Exception as e:
            log.debug("room switch failed: %s", e)
        return False

    def create_table(self) -> Optional[str]:
        """Ask PlayOK to open a fresh table in the current room."""
        try:
            res = self.game.evaluate("""
            () => {
              var btns = [...document.querySelectorAll('button')].filter(function(b){
                var r = b.getBoundingClientRect();
                return r.width > 4 && r.height > 4 && !b.disabled;
              });
              var b = btns.find(x => /newtab|new table|new tab|new game|โต๊ะใหม่|เกมใหม่/i.test(
                        (x.className || '') + ' ' + (x.innerText || '')));
              if (!b) return 'none';
              b.click();
              return 'clicked:' + (b.innerText || '').trim().slice(0, 20);
            }
            """)
            log.info("new table button -> %s", res)
        except Exception as e:
            log.debug("create_table failed: %s", e)
            return None
        end = time.time() + 5
        while time.time() < end:
            self._beat()
            try:
                h = (self.game.evaluate("location.hash") or "").lstrip("#")
            except Exception:
                h = ""
            if h.isdigit():
                return h
            time.sleep(0.3)
        return None

    def open_new_table(self, room: str = "") -> bool:
        """Create a brand-new table in ``room`` (or the current room) and open it.

        Uses the room page's "new game table" button, so the logged-in
        account becomes the table's creator/owner: the table settings
        (time control, rating restriction) stick and the bot can change or
        restore them itself.
        """
        self._beat()
        end = time.time() + 45
        info: Dict[str, Any] = {}
        while time.time() < end:
            self._beat()
            info = self.room_info()
            if info.get("room"):
                break
            time.sleep(0.5)
        if not info.get("room"):
            log.warning("PlayOK room list is not loaded yet — cannot create a "
                        "new table. %s", self._page_summary())
            return False
        if room and str(info.get("room") or "") != str(room):
            self._switch_room(room)
            time.sleep(0.4)
        new_id = self.create_table()
        if not new_id:
            log.warning("could not create a new table (no 'new game table' "
                        "button found in the room page)")
            return False
        self.table_id = new_id
        end = time.time() + 8
        while time.time() < end:
            self._beat()
            st = self.read_state()
            if st.get("hasTable") and f"#{new_id}" in (st.get("title") or ""):
                log.info("new table #%s created — at table: %s", new_id,
                         st.get("title"))
                return True
            time.sleep(0.3)
        log.info("new table #%s created (page is navigating to it)", new_id)
        return True

    def open_table(self, table_id: str, allow_create: bool = False,
                   quiet: bool = False, attempts: int = 4) -> bool:
        """Open ``table_id`` in its room; optionally create one if missing.

        ``quiet`` suppresses the "did not open in time" warning (used while
        the bot is patiently waiting for its own table to reappear) and
        ``attempts`` limits how many hash attempts are made.
        """
        table_id = str(table_id).lstrip("#")
        if table_id != self.table_id or not quiet:
            log.info("opening table #%s", table_id)
        self.table_id = table_id
        # The room list must be loaded first (WebSocket connected); otherwise
        # the "open table" request is dropped by the page.  Connecting can
        # take a while: the page tries wss:17003, then wss:443, then https.
        end = time.time() + 45
        info = {}
        while time.time() < end:
            self._beat()
            info = self.room_info()
            if info.get("room"):
                break
            time.sleep(0.5)
        if not info.get("room"):
            log.warning("PlayOK room list is not loaded yet — the page could "
                        "not reach the PlayOK WebSocket (ports 17003/443). "
                        "%s", self._page_summary())
            return False

        # A table can only be opened from its own room (#100..#199 -> room 100,
        # #300..#399 -> room 300, ...).  The app starts in whatever room it
        # likes, so switch to the right room first.
        try:
            room = str((int(self.table_id) // 100) * 100)
        except Exception:
            room = None
        if room and str(self.room_info().get("room") or "") != room:
            self._switch_room(room)

        for attempt in range(max(1, int(attempts))):
            try:
                if (self.game.evaluate("location.hash") or "") == f"#{self.table_id}":
                    self.game.evaluate("() => { location.hash = ''; }")
                    time.sleep(0.2)
                self.game.evaluate("(t) => { location.hash = '#' + t; }",
                                   self.table_id)
            except Exception as e:
                log.debug("hash set failed: %s", e)
            end = time.time() + 2.5
            while time.time() < end:
                self._beat()
                st = self.read_state()
                if st.get("hasTable") and f"#{self.table_id}" in (st.get("title") or ""):
                    log.info("at table: %s", st.get("title"))
                    return True
                time.sleep(0.3)
            time.sleep(0.3)

        # The table did not open.  Before assuming it is missing, check the
        # room list: a table that is listed there exists, it just did not
        # open in time (slow page) — never create a new table in that case.
        if allow_create:
            listed = False
            try:
                ri = self.room_info()
                if not room or str(ri.get("room") or "") == str(room):
                    listed = str(self.table_id) in [str(x) for x in
                                                    (ri.get("tables") or [])]
            except Exception:
                listed = False
            if listed:
                log.info("table #%s exists (listed in room %s) but did not "
                         "open in time — not creating a new table",
                         self.table_id, room)
                allow_create = False

        # The table does not exist (nobody has created it yet).  Optionally
        # ask PlayOK for a new table in this room.
        if allow_create:
            new_id = self.create_table()
            if new_id:
                log.warning("table #%s does not exist — PlayOK created table "
                            "#%s in room %s instead", self.table_id, new_id, room)
                # create_table() already navigated the page to #new_id, so
                # from now on this is our table even if the title takes a
                # moment to update.
                self.table_id = new_id
                end = time.time() + 5
                while time.time() < end:
                    self._beat()
                    st = self.read_state()
                    if st.get("hasTable") and f"#{new_id}" in (st.get("title") or ""):
                        return True
                    time.sleep(0.3)
                return True
        if quiet:
            return False
        st = self.read_state()
        try:
            body = (self.game.evaluate("document.body.innerText") or "")[:160].replace("\n", "|")
        except Exception:
            body = ""
        log.warning("table #%s did not open in time (title=%r body=%s)",
                    self.table_id, st.get("title"), body)
        return False

    # ── state ────────────────────────────────────────────────────────
    def read_state(self) -> Dict[str, Any]:
        raw = self.game.evaluate(READ_JS)
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except Exception:
                return {}
        return raw or {}

    def read_chat(self) -> List[Dict[str, str]]:
        try:
            raw = self.game.evaluate(CHAT_READ_JS)
            data = json.loads(raw) if isinstance(raw, str) else raw
            return data or []
        except Exception:
            return []

    def sit_options(self) -> List[Dict[str, int]]:
        try:
            raw = self.game.evaluate(SIT_JS)
            data = json.loads(raw) if isinstance(raw, str) else raw
            return data or []
        except Exception:
            return []

    def sit(self, preferred_seat: int = 0) -> Optional[int]:
        """Take a free seat; returns the table-column index (0/1) or None."""
        opts = self.sit_options()
        if not opts:
            return None
        choice = opts[0]
        if preferred_seat in (1, 2):
            for o in opts:
                if o.get("i") == preferred_seat - 1:
                    choice = o
                    break
        log.info("taking seat column %s", choice.get("i"))
        self.game.mouse.click(choice["x"], choice["y"])
        time.sleep(1.2)
        return int(choice["i"]) if choice.get("i") is not None else 0

    # ── table settings (time control & rating restriction) ───────────
    def read_options(self, table_id: str = "") -> Dict[str, Any]:
        """Read the table's current settings (tg / ttype) from the page."""
        try:
            raw = self.game.evaluate(OPTIONS_READ_JS, str(table_id or "").lstrip("#"))
            data = json.loads(raw) if isinstance(raw, str) else raw
            return data or {}
        except Exception as e:
            log.debug("read_options failed: %s", str(e)[:120])
            return {}

    def set_table_option(self, which: str, value: str) -> str:
        """Change a table setting through the page's own settings panel."""
        try:
            res = self.game.evaluate(OPTIONS_SET_JS, [which, value])
            log.info("table option %s=%s -> %s", which, value, res)
            return str(res)
        except Exception as e:
            log.warning("set table option %s=%s failed: %s", which, value,
                        str(e)[:120])
            return "error"

    def reload(self) -> bool:
        """Reload the page (fresh WebSocket) and go back to the table."""
        log.info("reloading the PlayOK page…")
        self._beat()
        try:
            self.game.goto(URL, timeout=45000)
        except Exception as e:
            log.warning("page reload failed: %s", e)
            return False
        self._beat()
        if not self._wait_room_ready(40):
            log.warning("room not ready after reload: %s", self._page_summary())
            return False
        time.sleep(0.8)
        return self.open_table(self.table_id, allow_create=self.allow_create)

    def press_start(self, state: Dict[str, Any]) -> bool:
        st = state.get("start")
        if not st:
            return False
        log.info("pressing START at (%.0f, %.0f)", st["x"], st["y"])
        self.game.mouse.click(st["x"], st["y"])
        return True

    def click_cell(self, state: Dict[str, Any], dcol: int, drow: int):
        br = state["brect"]
        cell = state["cell"]
        gx, gy = state["gx"], state["gy"]
        x = br["x"] + gx + (dcol + 0.5) * cell
        y = br["y"] + gy + (drow + 0.5) * cell
        self.game.mouse.click(x, y)

    # ── chat ─────────────────────────────────────────────────────────
    def send_chat(self, text: str) -> bool:
        text = (text or "").strip().replace("\n", " ")
        if not text:
            return False
        text = text[:240]
        try:
            inp = self.game.locator(".tcrdcont input[type=text]").first
            inp.wait_for(state="visible", timeout=2500)
            inp.click(timeout=2000)
            inp.fill(text, timeout=2000)
            inp.press("Enter", timeout=2000)
            log.info("chat → %s", text[:120])
            return True
        except Exception as e:
            log.warning("send_chat failed: %s", str(e)[:120])
            return False

    def screenshot(self, path: str):
        try:
            self.game.screenshot(path=path)
        except Exception:
            pass
