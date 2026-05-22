# 🤖 Telegram Backup Bot — Setup Guide

## VPS pe setup karo (5 minutes)

### Step 1 — Files upload karo
```bash
scp bot.py requirements.txt user@your-vps-ip:~/tgbackup/
ssh user@your-vps-ip
cd ~/tgbackup
```

### Step 2 — Python environment
```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### Step 3 — BotFather se Bot Token lo
1. Telegram pe @BotFather open karo
2. `/newbot` bhejo
3. Naam aur username do
4. Token copy karo (aise dikhega: `7123456789:AAF...`)

### Step 4 — Token set karo
```bash
export BOT_TOKEN="7123456789:AAFxxxxxxxxxxx"
```

Ya permanent ke liye:
```bash
echo 'export BOT_TOKEN="7123456789:AAFxxxxxxxxxxx"' >> ~/.bashrc
source ~/.bashrc
```

### Step 5 — Bot chalao
```bash
python3 bot.py
```

---

## Background mein run karo (recommended)

### Option A — screen (simple)
```bash
screen -S tgbot
python3 bot.py
# Ctrl+A then D to detach
# screen -r tgbot to reattach
```

### Option B — systemd service (best for VPS)
```bash
sudo nano /etc/systemd/system/tgbackup.service
```
Paste karo:
```ini
[Unit]
Description=Telegram Backup Bot
After=network.target

[Service]
Type=simple
User=YOUR_USERNAME
WorkingDirectory=/home/YOUR_USERNAME/tgbackup
Environment=BOT_TOKEN=YOUR_TOKEN_HERE
ExecStart=/home/YOUR_USERNAME/tgbackup/venv/bin/python3 bot.py
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```
```bash
sudo systemctl daemon-reload
sudo systemctl enable tgbackup
sudo systemctl start tgbackup
sudo systemctl status tgbackup
```

### Option C — nohup (quick)
```bash
nohup python3 bot.py > bot.log 2>&1 &
echo "PID: $!"
```

---

## Bot use kaise karein

```
/start   → Backup shuru karo
           Bot poochega: API ID → API Hash → Phone → OTP → (2FA agar ho)
           Phir automatically backup shuru ho jaayega

/status  → Backup ka progress dekho

/cancel  → Backup rok do

/help    → Commands list
```

## API ID/Hash kahan milega?
1. https://my.telegram.org/apps pe jao
2. Login karo
3. "API development tools" click karo
4. App create karo
5. `api_id` aur `api_hash` copy karo

---

## Important Notes

- **ZIP > 50MB**: Agar backup bahut bada ho toh bot ZIP send nahi kar payega.
  File VPS pe save rahegi, `scp` se download karo.
- **Sessions**: `sessions/` folder mein save hoti hain — dobara login nahi karna
- **Backups**: `backups/` folder mein save hoti hain
- **Logs**: `nohup.out` ya `bot.log` mein dekho agar koi issue ho

## File Structure
```
~/tgbackup/
├── bot.py
├── requirements.txt
├── sessions/
│   └── user_123456789.session
└── backups/
    └── backup_123456789_20250522_143022/
        ├── INDEX.json
        ├── 0001_Friend_Name/
        │   ├── messages.json
        │   └── messages.txt
        └── ...
```
