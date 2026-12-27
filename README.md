# Vantroot PlayOK Makruk Bot 🤖

บอทหมากรุกไทย (Makruk) บน PlayOK แบบ standalone สำหรับ deploy บน **EasyPanel** (Docker) — โหลดไฟล์ engine UCI (เช่น Fairy-Stockfish), นั่งโต๊ะตามที่สั่ง, คิดและเดินหมากภายในเวลาที่กำหนด, พิมพ์ข้อความต้อนรับเมื่อมีคนเข้าห้อง, และตอบแชทด้วย **DeepSeek API**

ทุกอย่างทำงานผ่าน **PlayOK WebSocket ของหน้าเว็บจริง** (โหลดหน้า PlayOK ใน Chromium แบบ headless) — ไม่มีการสแกนหน้าจอ ไม่ขยับ cursor และไม่ต้องเปิดหน้าต่างเบราว์เซอร์ทิ้งไว้

## ฟีเจอร์

- 🪑 **นั่งโต๊ะตามที่สั่ง** — กำหนด `TABLE_ID` แล้วบอทจะเข้าห้อง `#NNN` และนั่งที่นั่งว่าง (หรือเลือกที่นั่ง 1/2)
- ▶️ **กด START** อัตโนมัติเมื่อคู่แข่งพร้อม (ปิดได้ด้วย `AUTO_START=false`)
- ♟️ **เดินหมากด้วย engine** — โหลดไฟล์ engine ที่กำหนด (ถ้ายังไม่มีจะดาวน์โหลดจาก `ENGINE_URL` ให้เอง), คิดตาม `THINK_MS`, เดินในเวลาที่กำหนด (จำกัดตามเวลานาฬิกาก็ได้)
- 👋 **ทักทายคนใหม่** — พิมพ์ข้อความ `GREETING_TEXT` (รองรับ `{name}`) เมื่อมีคนเข้าโต๊ะ/ห้องใหม่
- 💬 **ตอบแชทด้วย DeepSeek** — มี system prompt (แก้ไขได้) และส่ง context ของเกมให้
  - ถ้าถามถึงสถานการณ์ในเกม → ใช้ **eval score** จาก engine ตอบ
  - ถ้าถามใบ้/ตาต่อไปควรเดินอะไร → ดึง **1st line (PV)** จาก engine มาตอบเป็นภาษาคน
  - ถ้าถามว่าผู้สร้างเป็นใคร → ตอบว่า **ทีมพัฒนาซอฟต์แวร์ Vantroot**
- 🔁 ** reconnect อัตโนมัติ** ถ้าหลุด/หน้าเว็บค้าง

## โครงสร้างไฟล์

```
playok-engine-bot/
├── bot.py            # ลูปหลัก: นั่งโต๊ะ, START, เดินหมาก, จัดการแชท
├── playok.py         # Playwright session: อ่านสถานะกระดาน/แชท, ส่งแชท, คลิกช่อง
├── engine.py         # UCI engine wrapper (thread-safe)
├── chat_ai.py        # จำแนกเจตนา, สร้าง context ให้ LLM, เรียก DeepSeek
├── makruk_state.py   # กฎ/FEN ของหมากรุกไทย
├── config.py         # อ่านค่าจาก env
├── Dockerfile
├── docker-compose.yml
├── .env.example
└── engine/           # ไม่ต้องวางไฟล์เองก็ได้ (โหลดอัตโนมัติ) — หรือใส่ไฟล์ engine ที่นี่
```

## ตั้งค่า (Environment Variables)

คัดลอก `.env.example` → `.env` แล้วแก้ค่า:

| ตัวแปร | ความหมาย | ค่าเริ่มต้น |
|---|---|---|
| `TABLE_ID` | เลขโต๊ะ PlayOK (เช่น `109` จาก `playok.com/en/makruk/#109`) | (ต้องใส่) |
| `PLAYOK_USER` / `PLAYOK_PASS` | บัญชี PlayOK ที่ใช้ล็อกอิน/นั่งโต๊ะ (จำเป็น) | (ต้องใส่) |
| `ALLOW_GUEST` | `true` = ยอมให้รันเป็น guest ถ้าไม่ใส่ user/pass (ไม่แนะนำ) | `false` |
| `SEAT` | `0` = ที่นั่งว่างใดก็ได้, `1`/`2` = เลือกที่นั่ง | `0` |
| `AUTO_SIT` / `AUTO_START` | นั่งโต๊ะ/กด START อัตโนมัติ | `true` |
| `CREATE_TABLE_IF_MISSING` | ถ้าโต๊ะ `TABLE_ID` ไม่มีอยู่: สลับไปห้องของโต๊ะนั้นแล้วสร้างโต๊ะใหม่ให้ (PlayOK กำหนดเลขเอง — ดูใน log) ถ้า `false` จะรอจนกว่าโต๊ะจะถูกสร้าง | `true` |
| `STAY_AT_TABLE` | `true` = บอทอยู่แต่กับโต๊ะของตัวเองเท่านั้น: พอถึงโต๊ะแล้ว (หรือสร้างโต๊ะเองตอนเริ่ม) จะไม่สร้าง/ย้ายไปโต๊ะอื่นเองอีก ถ้าโต๊ะหายไปจะรอเลขโต๊ะเดิมกลับมา; `false` = พฤติกรรมเดิม (สร้าง/ย้ายโต๊ะใหม่เมื่อโต๊ะหาย) | `true` |
| `TABLE_TIME` | เวลาต่อเกม (นาที): `3`, `5`, `7`, `10`, `15`, `20`, `30` — บอทจะตั้ง/รักษาไว้ที่โต๊ะของตัวเอง (เว้นว่าง = ใช้ค่าที่โต๊ะมีตอนบอทมาถึง) | ว่าง |
| `TABLE_RATING` | การจำกัดเรตติ้ง/ความเป็นส่วนตัว: `public`, `1200+`, `1350+`, `1500+`, `1650+`, `1800+`, `1950+`, `2100+`, `private` (เว้นว่าง = ใช้ค่าที่โต๊ะมีตอนบอทมาถึง) | ว่าง |
| `NEW_TABLE` | `true` = ให้บอทสร้างโต๊ะใหม่เองตอนเริ่ม (บอทเป็นเจ้าของโต๊ะ → time control / rating ที่ตั้งไว้จะคงอยู่ และถูกตั้งกลับให้อัตโนมัติถ้ามีอะไรไปรีเซ็ต) — ใช้คู่กับ `TABLE_TIME`, `TABLE_RATING`; ไม่ต้องตั้ง `TABLE_ID` ก็ได้ | `false` |
| `ROOM_ID` | ห้องที่ให้สร้างโต๊ะเมื่อ `NEW_TABLE=true` (เช่น `100` = chiangmai, `300` = khonkaen) | ว่าง |
| `ENGINE_PATH` | path ไฟล์ engine ในคอนเทนเนอร์ | `/app/engine/fairy-stockfish` |
| `ENGINE_URL` | URL ดาวน์โหลด engine ถ้ายังไม่มีไฟล์ (เว้นว่าง = ปิด) | Fairy-Stockfish x86-64 (latest) |
| `ENGINE_SHA256` | checksum ตรวจไฟล์ที่ดาวน์โหลด (ไม่บังคับ) | ว่าง |
| `ENGINE_VARIANT` | variant ของ engine | `makruk` |
| `ENGINE_THREADS`, `ENGINE_HASH` | UCI options | `1`, `64` |
| `ENGINE_OPTIONS` | option เพิ่มเติม เช่น `{"EvalFile":"/app/engine/makruk.nnue"}` | ว่าง |
| `THINK_MS` | เวลาคิดต่อตา (ms) | `600` |
| `TIME_FRACTION` | ถ้า > 0 จะจำกัดเวลาคิดไม่เกินสัดส่วนนี้ของเวลาที่เหลือ (เช่น `0.02`) | `0` |
| `HINT_THINK_MS`, `EVAL_THINK_MS` | เวลาคิดของ engine ตอนตอบแชท (ใบ้/ประเมิน) | `900`, `500` |
| `DEEPSEEK_API_KEY` | API key ของ DeepSeek | (ต้องใส่ถ้าจะให้ตอบแชท) |
| `DEEPSEEK_BASE_URL` | base URL (OpenAI-compatible) | `https://api.deepseek.com` |
| `DEEPSEEK_MODEL` | ชื่อโมเดล | `deepseek-chat` |
| `SYSTEM_PROMPT_FILE` | ไฟล์ข้อความ system prompt (แทนค่าเริ่มต้น) | ว่าง |
| `SYSTEM_PROMPT` | system prompt แบบข้อความบรรทัดเดียว | ค่าเริ่มต้นใน `config.py` |
| `GREETING_TEXT` | ข้อความทักทายเมื่อมีคนเข้าใหม่ (`{name}` = ชื่อคนนั้น) | ว่าง (ปิด) |
| `GREET_ON_JOIN` | เปิด/ปิดการทักทาย | `true` |
| `CREATOR_TEXT_TH` / `CREATOR_TEXT_EN` | คำตอบเมื่อถูกถามว่าผู้สร้างเป็นใคร | ทีม Vantroot |
| `CHAT_COOLDOWN_S` | เว้นระยะระหว่างข้อความที่บอทส่ง | `1.2` |
| `IGNORE_USERS` | ชื่อผู้ใช้ (คั่นด้วย `,`) ที่บอทจะไม่ตอบเลย | ว่าง |
| `PER_SENDER_COOLDOWN_S` | ตอบคนเดิมห่างกันอย่างน้อยกี่วินาที | `5` |
| `MAX_REPLIES_PER_SENDER` | ตอบคนเดิมได้สูงสุดกี่ครั้งในหน้าต่างเวลา | `5` |
| `SENDER_WINDOW_S` | ความยาวหน้าต่างเวลาสำหรับการจำกัดข้างต้น (วินาที) | `180` |
| `WATCHDOG_TIMEOUT_S` | ถ้าบอทไม่มีความคืบหน้านานเท่านี้วินาที (Playwright ค้าง) จะ kill browser แล้วเชื่อมต่อใหม่ | `90` |
| `IDLE_RELOAD_S` | ก่อนเริ่มเกม ถ้าสถานะโต๊ะไม่เปลี่ยนนานเท่านี้วินาที จะ reload หน้าเว็บ (WebSocket ใหม่) | `600` |
| `OPPONENT_STALL_S` | ตาฝ่ายตรงข้าม นาฬิกาควรเดินทุกวินาที ถ้านิ่งนานเท่านี้วินาทีถือว่าหน้าเว็บค้าง จะ reload | `180` |
| `LOG_LEVEL` | `INFO` / `DEBUG` | `INFO` |

## วิธี deploy บน EasyPanel

บอทโหลดไฟล์ engine ให้เองอัตโนมัติ (ดาวน์โหลด Fairy-Stockfish Linux x86-64 จาก `ENGINE_URL` ครั้งแรก แล้วเก็บไว้ใน volume) — **ไม่ต้องใช้ bind mount** และไม่ต้องมี SSH ไปวางไฟล์เอง

### 1. อัปโหลดโปรเจกต์ขึ้น GitHub
- push โฟลเดอร์นี้ขึ้น repo (มี `Dockerfile` อยู่ที่ root) — ไม่ต้อง commit ไฟล์ engine

### 2. สร้าง App ใน EasyPanel
1. **Create App** → ตั้งชื่อ เช่น `playok-makruk-bot` → เชื่อม GitHub repo (branch ที่ต้องการ)
2. **Build**: เลือก **Dockerfile** (path `./Dockerfile`)
3. **Environment Variables**: เพิ่ม
   - `TABLE_ID=109`
   - `DEEPSEEK_API_KEY=sk-...`
   - `THINK_MS=600`
   - `GREETING_TEXT=สวัสดีครับ {name} ยินดีต้อนรับครับ`
   - (จะเปลี่ยนเป็น engine ตัวอื่นค่อยตั้ง `ENGINE_URL` / `ENGINE_SHA256`)
4. **Mounts**: เพิ่มแบบ **Volume** (named volume — ไม่ใช่ bind)
   - Name: `engine-data`
   - Mount Path: `/app/engine`
5. กด **Deploy** แล้วดู **Logs**: จะเห็น `downloading engine: https://...` ครั้งแรก, `engine ready: fairy-stockfish (makruk)`, `seated at seat #...`, `playing ...`, `chat → ...`

### ทางเลือกอื่นสำหรับ engine
- **ใช้ engine ของตัวเอง** (เช่น build ที่มี NNUE หรือไฟล์ที่โหลดมาเอง): ตั้ง `ENGINE_URL=` (เว้นว่าง) แล้ว mount ไฟล์เข้า `/app/engine/fairy-stockfish` — จะเป็น bind mount (`/path/on/host/fairy-stockfish:/app/engine/fairy-stockfish:ro`) หรือ Volume ที่มีไฟล์อยู่ก็ได้
- **ฝังเข้า image ตั้งแต่ build** (ไม่ต้อง mount เลย): แก้ `Dockerfile` เพิ่ม
  ```dockerfile
  ADD https://github.com/fairy-stockfish/Fairy-Stockfish/releases/latest/download/fairy-stockfish_x86-64 /app/engine/fairy-stockfish
  ```
  (แต่ image จะใหญ่ขึ้นและต้อง rebuild เมื่ออยากอัปเดต engine)

### หรือใช้ Docker Compose ใน EasyPanel
สร้าง App ประเภท **Compose** แล้ววาง `docker-compose.yml` นี้ (ใช้ named volume `engine-data`):

```yaml
services:
  playok-bot:
    build: .
    restart: unless-stopped
    env_file: .env
    volumes:
      - engine-data:/app/engine
    shm_size: "512m"

volumes:
  engine-data:
```

### รันในเครื่อง (ทดสอบ)
```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium     # หรือใช้ BROWSER_EXECUTABLE ชี้ chromium ที่มีอยู่
cp .env.example .env                       # แก้ TABLE_ID / DEEPSEEK_API_KEY
python bot.py
```

## หมายเหตุการทำงาน

- **ล็อกอินบัญชีPlayOK**: บอทล็อกอินด้วย `PLAYOK_USER` / `PLAYOK_PASS` ผ่านฟอร์มของ PlayOK (ไม่ใช้ guest) ถ้าใส่รหัสผิดจะหยุดพร้อมข้อความ `PlayOK login failed: wrong username or password` ใน log — ถ้าบัญชีถูกใช้ล็อกอินอยู่ที่อื่นอยู่ อาจถูกเตะ/ไม่เข้า room (ดูข้อความ `login submitted: ...` ใน log)
- **ช่องทาง**: บอทโหลดหน้า PlayOK ใน Chromium และใช้ WebSocket ของหน้าเว็บนั้นทั้งหมด (นั่งโต๊ะ → `[83,table,seat]`, START → `[85,table]`, เดินหมากผ่านคลิกช่อง, แชท → `[81,table]`) จึงไม่ต้องใช้หน้าจอ/cursor และใช้ได้แม้เป็นเซิร์ฟเวอร์ไม่มีจอ
- **การอ่านกระดาน**: อ่านสถานะหมาก/ผู้เล่น/นาฬิกาจาก DOM ของ PlayOK โดยตรง (ไม่คลาดเคลื่อนเหมือน OCR)
- **สี**: ดูจากสี swatch ของที่นั่ง (`#1` ขาว, `#2` ดำ) และกระดานจะถูกวาดจากฝั่งเรา
- **แชท**: อ่านจากกล่องแชทของโต๊ะ — ข้อความระบบ `+ ชื่อ ... joins` ใช้ทักทาย, ข้อความจากผู้เล่นจะถูกส่งให้ DeepSeek พร้อม context (FEN, ตาที่เดินล่าสุด, eval, best line) ตามชนิดคำถาม
- **กันบอทคุยกับตัวเอง**: บอทรูจักชื่อล็อกอินของตัวเองตั้งแต่ก่อนนั่งโต๊ะ, จำข้อความที่ตัวเองส่งเพื่อข้ามข้อความ echo ของตัวเอง (แม้ชื่อผู้ส่งจะไม่ตรง), ไม่ทักทาย system message ของตัวเอง, ตรวจพบคำตอบ canned ของบอทตัวอื่น (ข้อความ Vantroot/ข้อความทักทาย) แล้วเลิกตอบชื่อนั้น และจำกัดการตอบต่อคน (cooldown + จำนวนครั้ง)
- **ส่งประวัติการเดินให้ engine**: บอทสะสมรายการเดินทั้งเกม (UCI เช่น `g1e2 g8e7 …`) จากการเปลี่ยนกระดาน แล้วส่งเป็น `position fen <Starting FEN> moves <m1> <m2> …` ให้ engine ทุกครั้งที่คิด (รวมถึงตอนตอบใบ้/ประเมิน) แทนการส่งแค่ FEN ปัจจุบัน — engine จึงเห็นประวัติการซ้ำ/กติกาการนับได้จริง (log บรรทัด `playing ...` จะบอกด้วยว่า `0 moves`, `12 moves` หรือ `position only`)
  - เริ่มเกมใหม่ (กระดานกลับไปตำแหน่งเริ่มต้น) → ส่ง `ucinewgame` และเริ่มประวัติใหม่
  - ถ้าประวัติไม่ครบหรือไม่ตรงกับกระดาน (เช่น เพิ่งเข้าเกมกลางคัน, หน้าเว็บกระโดดข้ามหลายตา) → ถอยไปส่ง `position fen` อย่างเดียวโดยอัตโนมัติ
  - ถ้าฝ่ายตรงข้ามเดินตอบกลับมาเร็วมากจนเข้ามาในรอบ poll เดียวกับตาของเรา บอทจะประกอบการเดินของเราที่รู้อยู่แล้วเข้ากับกระดานเพื่อถอดการเดินของฝ่ายตรงข้ามได้ทัน (ไม่เสียประวัติ)
- **อยู่กับโต๊ะเดิมเสมอ (`STAY_AT_TABLE=true`)**: เมื่อบอทเข้าถึงโต๊ะของตัวเองแล้ว (หรือสร้างโต๊ะให้ตอนเริ่มเพราะ `TABLE_ID` ไม่มี) จะ **ไม่สร้างโต๊ะใหม่/ไม่ย้ายไปโต๊ะอื่นเอง** — ก่อนหน้านี้ reconnect ทุกครั้งจะกลับไปใช้ `TABLE_ID` เดิม (ซึ่งอาจไม่มีแล้ว) แล้วสร้าง/to๊ะใหม่ให้บอทกระโดดไปโต๊ะอื่นเรื่อยๆ; ตอนนี้ reconnect/reload กลับไปที่โต๊ะที่ผูกไว้เสมอ ถ้าโต๊ะหายไปจะรอเลขโต๊ะเดิมกลับมา (log: `table #NNN is not available right now — waiting for it to come back`) และถ้าโต๊ะกลับมาก็จะนั่งใหม่เอง — ถ้าต้องการพฤติกรรมเก่าให้ตั้ง `STAY_AT_TABLE=false`
- **รักษา time control และการจำกัด rating ของโต๊ะ**: บอทอ่านค่าตั้งโต๊ะ (เวลาต่อเกม + public/1200+/1350+/…/private) จากแผง settings ของหน้า PlayOK ตอนที่มาถึงโต๊ะ แล้วจดจำไว้ (หรือใช้ค่าจาก `TABLE_TIME` / `TABLE_RATING` ถ้าตั้งไว้) และตรวจซ้ำทุก ~2 วินาที — ถ้าค่าเปลี่ยน (เช่น PlayOK รีเซ็ตโต๊ะกลับเป็น public/เวลา default หลัง browser ที่กดตั้งโต๊ะปิดหรือหลุด) บอทจะ log ว่า `table settings changed: ...` และ **ตั้งค่ากลับให้ทันทีที่บอทคุมการตั้งค่าโต๊ะได้** (คือตอนที่บอทเป็นเจ้าของโต๊ะ เช่นสร้างโต๊ะเองด้วย `NEW_TABLE=true` หรือ PlayOK โอนโต๊ะให้) — ข้อจำกัดของ PlayOK: มีแค่เจ้าของโต๊ะ (คนที่กดสร้างโต๊ะ) เท่านั้นที่แก้ settings ได้ ถ้าโต๊ะยังเป็นของ browser ผู้ใช้ บอทจะได้แค่ตรวจพบ + แจ้งเตือน; ถ้าอยากให้ค่าคงอยู่ถาวรโดยไม่ต้องเปิด browser ค้างไว้ ให้ใช้ `NEW_TABLE=true` + `TABLE_TIME` + `TABLE_RATING` (บอทสร้างโต๊ะเอง เป็นเจ้าของเอง) — และบอทจะไม่ตั้ง rating restriction ที่สูงกว่าเรตของบอทเอง (กัน PlayOK เตะบอทออกจากโต๊ะ)
- **eval score**: ค่าจาก engine ถูกแปลงเป็นมุมมองสีขาว (+ = ขาวได้เปรียบ) ก่อนส่งให้ LLM
- **ใบ้**: ใช้ 1st line (PV) ของ engine แปลงเป็นภาษาคน เช่น `เม็ด d1→e2` แล้วให้ LLM เรียบเรียงคำตอบ
- **ผู้สร้าง**: ถ้าถูกถามว่าสร้างโดยใคร จะตอบข้อความ Vantroot (กำหนดเองได้ผ่าน `CREATOR_TEXT_*`) และอยู่ใน system prompt ด้วย
- **เดินไม่ติดก็ลองใหม่เอง**: ถ้าคลิกเดินหมากแล้วกระดานไม่เปลี่ยน บอทจะลองเดินซ้ำในตำแหน่งเดิม (ใช้หมากที่คิดไว้แล้ว ไม่คิดใหม่) ทุก ~2–3 วินาที สูงสุด 4 ครั้ง — ถ้ายังไม่ติดจะ reload หน้าเว็บ + restart engine แล้วเล่นต่อ; ถ้ากระดานเปลี่ยนแต่หน้าเว็บยังบอกว่าตาฝั่งเรา (move ถูกปฏิเสธ) จะรอ ~8 วินาทีแล้วเดินใหม่; ถ้าลูกศรบอกตาหายหลังฝ่ายตรงข้ามเดิน จะอนุมานว่าเป็นตาของเราจากการเปลี่ยนกระดาน
- **engine ไม่ตายเงียบ**: ทุกครั้งที่คิดจะส่ง `isready`/`readyok` เป็น barrier กัน `bestmove` เก่าค้างมาจากครั้งก่อน, ถ้า engine ค้าง/ตาย/ส่งหมากผิดกฎ จะ restart engine อัตโนมัติ และถ้าเวลานาฬิกาเหลือน้อยหรือ engine ยังไม่ตอบ จะเดินหมากกฎหมายถูกแทนทันที (ไม่ปล่อยให้หมดเวลา)
- **Watchdog กันPlaywrightค้าง**: thread เฝ้าดูความคืบหน้า ถ้า tick ไม่เดินนานเกิน `WATCHDOG_TIMEOUT_S` วินาที จะ kill process ของ Chromium/Playwright driver แล้วให้ loop สร้าง browser + session ใหม่เอง (ถ้ายังค้างซ้ำ 4 ครั้งจะ exit เพื่อให้ container restart) — ครอบคลุมทั้งหน้าเว็บค้าง, `evaluate` ค้าง, และ WebSocket ตายแบบเงียบ
- **ตรวจหน้าเว็บค้าง (WebSocket ตายเงียบ)**: ก่อนเกมถ้าสถานะโต๊ะไม่เปลี่ยนนานเกิน `IDLE_RELOAD_S` หรือตอนตาฝ่ายตรงข้ามถ้านาฬิกาของเขานิ่งเกิน `OPPONENT_STALL_S` (ปกติต้องเดินทุกวินาที) จะ reload หน้าเว็บเพื่อต่อ WebSocket ใหม่ + นั่งโต๊ะใหม่เอง
- **แชทไม่แย่งเวลาเดินหมาก**: ระหว่างเป็นตาของเรา บอทจะไม่ส่งข้อความแชท (เก็บคิวไว้ส่งหลังเดินเสร็จ) และส่งได้ครั้งละ 1 ข้อความต่อ tick

## ข้อควรระวัง
- PlayOK เป็นบริการของบุคคลที่สาม การใช้บอทอัตโนมัติอาจขัดข้อตกลงการใช้งานและเสี่ยงถูกจำกัดบัญชี/IP — ใช้ด้วยความรับผิดชอบ
- หาก PlayOK เปลี่ยนโครงสร้างหน้าเว็บ อาจต้องอัปเดต selector ใน `playok.py`
