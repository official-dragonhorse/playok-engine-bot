# Vantroot PlayOK Makruk Bot 🤖

บอทหมากรุกไทย (Makruk) บน PlayOK แบบ standalone สำหรับ deploy บน **EasyPanel** (Docker) — โหลดไฟล์ engine UCI (เช่น Fairy-Stockfish), นั่งโต๊ะตามที่สั่ง, คิดและเดินหมากภายในเวลาที่กำหนด, พิมพ์ข้อความต้อนรับเมื่อมีคนเข้าห้อง, และตอบแชทด้วย **DeepSeek API**

ทุกอย่างทำงานผ่าน **PlayOK WebSocket ของหน้าเว็บจริง** (โหลดหน้า PlayOK ใน Chromium แบบ headless) — ไม่มีการสแกนหน้าจอ ไม่ขยับ cursor และไม่ต้องเปิดหน้าต่างเบราว์เซอร์ทิ้งไว้

## ฟีเจอร์

- 🪑 **นั่งโต๊ะตามที่สั่ง** — กำหนด `TABLE_ID` แล้วบอทจะเข้าห้อง `#NNN` และนั่งที่นั่งว่าง (หรือเลือกที่นั่ง 1/2)
- ▶️ **กด START** อัตโนมัติเมื่อคู่แข่งพร้อม (ปิดได้ด้วย `AUTO_START=false`)
- ♟️ **เดินหมากด้วย engine** — โหลดไฟล์ engine ที่กำหนด, คิดตาม `THINK_MS`, เดินในเวลาที่กำหนด (จำกัดตามเวลานาฬิกาก็ได้)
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
└── engine/           # วางไฟล์ engine ที่นี่ (เช่น fairy-stockfish)
```

## ตั้งค่า (Environment Variables)

คัดลอก `.env.example` → `.env` แล้วแก้ค่า:

| ตัวแปร | ความหมาย | ค่าเริ่มต้น |
|---|---|---|
| `TABLE_ID` | เลขโต๊ะ PlayOK (เช่น `109` จาก `playok.com/en/makruk/#109`) | (ต้องใส่) |
| `PLAYOK_USER` / `PLAYOK_PASS` | ล็อกอินด้วยบัญชี (เว้นว่าง = เล่นเป็น guest) | ว่าง |
| `SEAT` | `0` = ที่นั่งว่างใดก็ได้, `1`/`2` = เลือกที่นั่ง | `0` |
| `AUTO_SIT` / `AUTO_START` | นั่งโต๊ะ/กด START อัตโนมัติ | `true` |
| `ENGINE_PATH` | path ไฟล์ engine ในคอนเทนเนอร์ | `/app/engine/fairy-stockfish` |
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
| `LOG_LEVEL` | `INFO` / `DEBUG` | `INFO` |

## วิธี deploy บน EasyPanel

### 1. เตรียมโปรเจกต์
- อัปโหลดโฟลเดอร์นี้ขึ้น GitHub (หรือใช้วิธีวางไฟล์ใน server ก็ได้)
- วางไฟล์ engine (Linux x86-64) ไว้ใน `engine/` เช่น `engine/fairy-stockfish` และ `chmod +x engine/fairy-stockfish`
  - ดาวน์โหลด Fairy-Stockfish (Linux) ได้จาก https://github.com/fairy-stockfish/Fairy-Stockfish/releases (เลือกไฟล์ `fairy-stockfish-*_x86-64` หรือ largeboard)
  - ถ้าใช้ NNUE ให้วางไฟล์ `.nnue` ไว้ใน `engine/` ด้วย แล้วตั้ง `ENGINE_OPTIONS={"EvalFile":"/app/engine/makruk.nnue"}`

### 2. สร้าง App ใน EasyPanel (แบบ Dockerfile)
1. **Create App** → ตั้งชื่อ เช่น `playok-makruk-bot` → เชื่อม GitHub repo
2. **Build**: เลือก **Dockerfile** (path `./Dockerfile`)
3. **Environment Variables**: เพิ่ม `TABLE_ID`, `DEEPSEEK_API_KEY`, `THINK_MS`, `GREETING_TEXT`, … (ตามตารางด้านบน)
4. **Mounts**: เพิ่ม volume mount
   - Source: `./engine` (หรือ path ที่เก็บไฟล์ engine บน server)
   - Target: `/app/engine`
5. กด **Deploy** แล้วดู **Logs** — จะเห็น `seated at seat #...`, `playing ...`, `chat → ...`

### 3. หรือใช้ Docker Compose ใน EasyPanel
สร้าง App ประเภท **Compose** แล้ววาง `docker-compose.yml` นี้ (พร้อม `.env` และโฟลเดอร์ `engine/`):

```yaml
services:
  playok-bot:
    build: .
    restart: unless-stopped
    env_file: .env
    volumes:
      - ./engine:/app/engine:ro
    shm_size: "512m"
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

- **ช่องทาง**: บอทโหลดหน้า PlayOK ใน Chromium และใช้ WebSocket ของหน้าเว็บนั้นทั้งหมด (นั่งโต๊ะ → `[83,table,seat]`, START → `[85,table]`, เดินหมากผ่านคลิกช่อง, แชท → `[81,table]`) จึงไม่ต้องใช้หน้าจอ/cursor และใช้ได้แม้เป็นเซิร์ฟเวอร์ไม่มีจอ
- **การอ่านกระดาน**: อ่านสถานะหมาก/ผู้เล่น/นาฬิกาจาก DOM ของ PlayOK โดยตรง (ไม่คลาดเคลื่อนเหมือน OCR)
- **สี**: ดูจากสี swatch ของที่นั่ง (`#1` ขาว, `#2` ดำ) และกระดานจะถูกวาดจากฝั่งเรา
- **แชท**: อ่านจากกล่องแชทของโต๊ะ — ข้อความระบบ `+ ชื่อ ... joins` ใช้ทักทาย, ข้อความจากผู้เล่นจะถูกส่งให้ DeepSeek พร้อม context (FEN, ตาที่เดินล่าสุด, eval, best line) ตามชนิดคำถาม
- **eval score**: ค่าจาก engine ถูกแปลงเป็นมุมมองสีขาว (+ = ขาวได้เปรียบ) ก่อนส่งให้ LLM
- **ใบ้**: ใช้ 1st line (PV) ของ engine แปลงเป็นภาษาคน เช่น `เม็ด d1→e2` แล้วให้ LLM เรียบเรียงคำตอบ
- **ผู้สร้าง**: ถ้าถูกถามว่าสร้างโดยใคร จะตอบข้อความ Vantroot (กำหนดเองได้ผ่าน `CREATOR_TEXT_*`) และอยู่ใน system prompt ด้วย

## ข้อควรระวัง
- PlayOK เป็นบริการของบุคคลที่สาม การใช้บอทอัตโนมัติอาจขัดข้อตกลงการใช้งานและเสี่ยงถูกจำกัดบัญชี/IP — ใช้ด้วยความรับผิดชอบ
- หาก PlayOK เปลี่ยนโครงสร้างหน้าเว็บ อาจต้องอัปเดต selector ใน `playok.py`
