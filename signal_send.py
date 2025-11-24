import requests

# --- CONFIGURATION ---
# The token for your Signal GENERATOR Bot
GENERATOR_BOT_TOKEN = "8415771907:AAFdWjNuP3DALX0Sds-HctF-vMt1sNwH35I" 

# The username of your channel (e.g., "@my_test_channel")
# You can also use the ID like -100...
CHANNEL_USERNAME = -1003022763896 

# The signal message
MESSAGE = "ACME_SIGNAL: SELL BTCUSDT price 12345 timeframe 1h"
# --- END CONFIGURATION ---

url = f"https://api.telegram.org/bot{GENERATOR_BOT_TOKEN}/sendMessage"
data = {"chat_id": CHANNEL_USERNAME, "text": MESSAGE}

try:
    response = requests.post(url, data=data)
    response.raise_for_status()
    print("Signal sent successfully!")
    print(response.json())
except requests.exceptions.HTTPError as e:
    print("Error sending signal:")
    print(e.response.json())