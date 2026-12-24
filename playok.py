"""PlayOK table session driven through a headless Chromium (Playwright).

The real PlayOK page is used as the client: every action (taking a seat,
pressing START, moving, chatting) goes through the page's own PlayOK
WebSocket — no screen capture, no mouse cursor, no OS automation.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, List, Optional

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


class PlayOKSession:
    def __init__(self, cfg):
        self.cfg = cfg
        self._pw = None
        self.browser = None
        self.ctx = None
        self.lobby = None
        self.game = None
        self.table_id = str(cfg.table_id)

    # ── lifecycle ────────────────────────────────────────────────────
    def start(self):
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
        self.lobby = self.ctx.new_page()
        self.lobby.goto(URL, timeout=60000)
        self.lobby.wait_for_selector("text=GUEST", timeout=40000)
        self._enter_room()
        self.open_table(self.table_id)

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

    def _enter_room(self):
        cfg = self.cfg
        if cfg.username and cfg.password:
            try:
                self._login()
                return
            except Exception as e:
                log.warning("login failed (%s) — falling back to guest", e)
                self.lobby.goto(URL, timeout=60000)
                self.lobby.wait_for_selector("text=GUEST", timeout=40000)
        self._guest()

    def _login(self):
        page = self.lobby
        log.info("logging in as %s", self.cfg.username)
        btn = page.locator("button:has-text('LOG IN')").first
        btn.click()
        page.wait_for_selector("input[name='username']", timeout=15000)
        page.fill("input[name='username']", self.cfg.username)
        page.fill("input[name='pw']", self.cfg.password)
        page.locator("form[name='f'] button, button:has-text('log in >')").first.click()
        page.wait_for_load_state("domcontentloaded")
        time.sleep(3)
        # after login, open the room: the page may show an ENTER/PLAY button
        # or reload straight into the app.
        if not self._is_room_page(page):
            for sel in ("button:has-text('PLAY')", "button:has-text('ENTER')",
                        "a:has-text('PLAY')"):
                try:
                    if page.locator(sel).count():
                        with self.ctx.expect_page(timeout=15000) as info:
                            page.locator(sel).first.click()
                        self.game = info.value
                        break
                except Exception:
                    continue
        if self.game is None:
            self._guest()

    @staticmethod
    def _is_room_page(page) -> bool:
        try:
            return bool(page.evaluate(
                "!!(document.querySelector('#appcont') && "
                "(document.querySelector('.bcont') || document.querySelectorAll('a').length > 8))"))
        except Exception:
            return False

    def _guest(self):
        log.info("entering PlayOK as guest")
        page = self.lobby
        try:
            with self.ctx.expect_page(timeout=20000) as info:
                page.locator("button:has-text('GUEST'), a:has-text('GUEST')").first.click()
            self.game = info.value
            self.game.wait_for_load_state("domcontentloaded")
        except Exception:
            # popup blocked: try the current page (it may have navigated)
            self.game = page
        # wait for the room UI
        for _ in range(40):
            if self._is_room_page(self.game):
                break
            time.sleep(0.5)
        time.sleep(1.5)
        log.info("room ready: %s", self.game.title())

    # ── table ────────────────────────────────────────────────────────
    def open_table(self, table_id: str):
        self.table_id = str(table_id).lstrip("#")
        log.info("opening table #%s", self.table_id)
        try:
            self.game.evaluate("() => { location.hash = ''; }")
        except Exception:
            pass
        time.sleep(0.3)
        self.game.evaluate("(t) => { location.hash = '#' + t; }", self.table_id)
        end = time.time() + 10
        while time.time() < end:
            st = self.read_state()
            if st.get("hasTable") and f"#{self.table_id}" in (st.get("title") or ""):
                log.info("at table: %s", st.get("title"))
                return True
            time.sleep(0.4)
        log.warning("table #%s did not open in time", self.table_id)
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
            inp.wait_for(state="visible", timeout=3000)
            inp.click()
            inp.fill(text)
            inp.press("Enter")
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
