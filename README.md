# US Stock Pro — Live Analysis Dashboard (iPhone / iPad / Web)

Dashboard วิเคราะห์หุ้นสหรัฐแบบเรียลไทม์ รองรับการค้นหา **หุ้นสหรัฐทุกตัว** (เช่น `NVDA`, `ANT`, `MU`, `AMD`, `LLY`, `AAPL`, `MSFT`, `GOOGL`, `TSLA`, `AMZN`, `SPY`)

## แหล่งข้อมูลจริงที่เป็นทางการ / สาธารณะ
- **CNBC Live Quote API**: ราคาเรียลไทม์, Market Cap, Enterprise Value, P/E, Forward P/E, EPS, Forward EPS, P/S, Forward P/S, Revenue TTM, Forward Sales, EBITDA, Gross/Net Margin, ROE, Debt/Equity, Cash, Beta, Dividend Yield, 52W High/Low
- **CNBC Harmony Chart API** (สำรองด้วย Yahoo Finance): กราฟแท่งเทียน OHLCV รายวันย้อนหลัง 2 ปี
- **SEC EDGAR (`sec.gov`)**: งบการเงิน 10-K / 10-Q / 8-K / S-1 / 424B4 และข้อมูล XBRL Company Facts คำนวณ Standalone Quarterly & TTM Free Cash Flow
- **Google News RSS**: ข่าวสารสดล่าสุดของแต่ละหุ้น

## ฟีเจอร์หลัก
- `Price`: ราคาสด, OHLCV, กราฟแท่งเทียน/เส้น, Volume, 52W Range, YTD, แตะ/ลากบน iPhone & iPad ได้
- `Fundamentals`: อัตราส่วน Valuation & Profitability + กราฟงบ 8 ไตรมาสจาก SEC XBRL
- `ER`: สรุปผลประกอบการไตรมาสล่าสุด + รายได้รายปี + ลิงก์เปิดเอกสารทางการ SEC.gov
- `Bull / Bear`: วิเคราะห์จุดแข็งและจุดเสี่ยงอัตโนมัติจากข้อมูลจริง + ฟีดข่าวสด
- `Support / Resistance`: S1–S3 / R1–R3 จาก Swing Pivot Clusters จริง + Classic Pivot
- `Fibonacci`: Retracement (`0%–100%`) & Extension (`127.2%`, `161.8%`) + เครื่องคำนวณ R/R กำหนดเอง
- `Elliott Wave`: ตรวจจับโครงสร้างคลื่นอัตโนมัติด้วย ZigZag พร้อมตรวจสอบกฎ Wave 2 / Wave 4 และจุด Invalidation
- `Watchlist`: เปรียบเทียบหุ้นที่ปักหมุดไว้ทั้งหมดในคลิกเดียว

## วิธีเปิดใช้งานตลอดเวลาบน iPhone & iPad (Deploy ฟรี ~2 นาที)

> เนื่องจากระบบนี้มี Backend API สำหรับดึงข้อมูลหุ้นสด จึงต้องวางบนเว็บโฮสต์ที่มี HTTPS เพื่อให้ iPhone/iPad เปิดได้ทุกที่ตลอดเวลา

1. อัปโหลดโฟลเดอร์ `us-stock-dashboard/` ขึ้น GitHub repository ของคุณ
2. เข้า [render.com](https://render.com) (หรือ [railway.app](https://railway.app)) แล้วเลือก **New → Web Service / Blueprint**
3. เชื่อมต่อ repository (ไฟล์ `render.yaml` และ `Dockerfile` พร้อมใช้งานแล้ว)
4. กด **Deploy** จะได้ลิงก์ `https://your-app.onrender.com`
5. เปิดลิงก์นี้บน **Safari (iPhone / iPad)** → กดปุ่ม **Share → Add to Home Screen** เพื่อใช้งานเหมือนแอป iOS เต็มหน้าจอ!

## รันในเครื่อง (Local)
```bash
pip install -r requirements.txt
uvicorn server:app --host 0.0.0.0 --port 8000
```
แล้วเปิด `http://localhost:8000` (หรือ `http://<IP-เครื่อง>:8000` บน Wi-Fi เดียวกันจาก iPhone/iPad)
