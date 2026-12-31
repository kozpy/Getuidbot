GetUIDBot

A simple and lightweight Telegram bot to retrieve Telegram user and chat IDs with an integrated admin panel and anti-spam protection.

Features

- Get Telegram User IDs
- Get Telegram Chat IDs
- Admin Panel
- Anti-Spam Protection
- SQLite Database
- User Management
- Broadcast Messages
- CSV Export Support
- Lightweight & Easy to Deploy
- Single-file Python implementation

Requirements

- Python 3.10+
- Telegram Bot Token
- Required Python packages listed in "requirements.txt"

Installation

git clone https://github.com/kozpy/Getuidbot.git
cd Getuidbot
pip install -r requirements.txt

Configuration

Set your Telegram Bot Token as an environment variable.

export BOT_TOKEN="YOUR_TELEGRAM_BOT_TOKEN"

Configure other required environment variables according to your "bot.py" file.

Never hardcode your API keys, bot tokens, or credentials into the source code.

Run the Bot

python bot.py

Project Structure

Getuidbot/
├── bot.py
├── requirements.txt
├── .gitignore
└── README.md

Disclaimer

This project is intended for educational and legitimate Telegram bot development purposes.

- Do not use this bot for spam or abuse.
- Respect Telegram's Terms of Service.
- Protect users' personal information.
- Keep credentials private and secure.

License

This project is intended to be open-source. A license file should be added before redistribution to define the permissions for use, modification, and distribution.

---

Developed by Kozpy

GitHub: https://github.com/kozpy
