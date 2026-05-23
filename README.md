# Telegram Backup Bot — Setup Guide

## Ye karo sirf EK BAAR

### Step 1 — Apne PHONE (Termux) ya LOCAL PC pe chalao

```bash
pip install telethon
python3 session_gen.py
```

API ID, Hash, Phone, OTP daal do → ek lambi string milegi jaise:
```
1BVtsOKABu3Hj9fX2mN....(200+ characters)
```
Woh copy karke rakho.

---

### Step 2 — VPS pe bot setup

```bash
# Files upload karo (bot.py, requirements.txt)
scp bot.py requirements.txt user@your-vps:~/tgbackup/
ssh user@your-vps
cd ~/tgbackup

# Install
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# BotFather se token lo (@BotFather → /newbot)
export BOT_TOKEN="7123456789:AAFxxxxxxxxxxxxxxxxx"

# Background mein chalao
screen -S tgbot
python3 bot.py
# Ctrl+A + D → detach
```

---

### Step 3 — Bot use karo

```
/start
→ API ID bhejo
→ API Hash bhejo  
→ StringSession bhejo (session_gen.py se mili thi)
→ Backup automatically shuru ho jaayega!
→ ZIP file milegi jab done ho
```

---

## Agar ZIP > 50MB ho (bada account)

Bot bata dega. Tab VPS se manually download karo:
```bash
scp user@your-vps:~/tgbackup/backups/backup_*.zip ~/Desktop/
```

## Common Issues

| Problem | Fix |
|---------|-----|
| "Session invalid" | session_gen.py dobara chalao |
| Bot respond nahi kar raha | `screen -r tgbot` se logs dekho |
| ZIP nahi aayi | /status check karo, ya VPS pe `backups/` folder dekho |
| Bot token error | BOT_TOKEN env variable sahi set hai? |
