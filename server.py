import os
import logging
import re
import httpx
from fastapi import FastAPI, Request, HTTPException
from dotenv import load_dotenv
from supabase import create_client, Client
from postgrest.exceptions import APIError

# --- Basic Setup ---
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)
load_dotenv()

# --- Environment Variable Loading & Supabase Connection ---
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN")
WHATSAPP_PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID")
if not all([SUPABASE_URL, SUPABASE_KEY, WHATSAPP_TOKEN, WHATSAPP_PHONE_NUMBER_ID]):
    raise ValueError("One or more essential environment variables are missing.")
try:
    supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
    logger.info("Server successfully connected to Supabase.")
except Exception as e:
    logger.error(f"Server failed to connect to Supabase: {e}")
    exit()

# --- Data Parsing and API Functions ---

def parse_signal(message_text: str) -> dict | None:
    """
    Parses a trade signal message using more flexible regular expressions.
    """
    logger.info(f"Attempting to parse signal: '{message_text}'")
    
    # More robust patterns to handle variations
    signal_type_match = re.search(r"\b(BUY|SELL|LONG|SHORT)\b", message_text, re.IGNORECASE)
    pair_match = re.search(r"\b([A-Z]{3,6}/?[A-Z]{3,6})\b", message_text, re.IGNORECASE) # Handles BTCUSDT, BTC/USDT etc.
    price_match = re.search(r"(?:price|at|@)\s*([\d.]+)", message_text, re.IGNORECASE) # Handles "price 123", "at 123", "@ 123"
    timeframe_match = re.search(r"(?:timeframe|tf)\s*(\w+)", message_text, re.IGNORECASE) # Handles "timeframe 1h", "tf 1h"

    # Log each match attempt for better debugging
    if not signal_type_match: logger.warning("Parser failed: Could not find signal type.")
    if not pair_match: logger.warning("Parser failed: Could not find currency pair.")
    if not price_match: logger.warning("Parser failed: Could not find price.")
    if not timeframe_match: logger.warning("Parser failed: Could not find timeframe.")

    if all([signal_type_match, pair_match, price_match, timeframe_match]):
        parsed_data = {
            "type": signal_type_match.group(1).upper(),
            "pair": pair_match.group(1).upper().replace('/', ''), # Standardize pair format
            "price": price_match.group(1),
            "timeframe": timeframe_match.group(1)
        }
        logger.info(f"Successfully parsed signal: {parsed_data}")
        return parsed_data
    
    return None

async def send_whatsapp_message(recipient_number: str, signal_data: dict):
    """
    Sends a formatted trade signal to a user's WhatsApp using the default 'hello_world' template for testing.
    """
    # --- MODIFIED FOR TESTING ---
    template_name = "hello_world"
    url = f"https://graph.facebook.com/v18.0/{WHATSAPP_PHONE_NUMBER_ID}/messages"
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}", "Content-Type": "application/json"}
    
    # The 'hello_world' template has no components or parameters
    payload = {
        "messaging_product": "whatsapp",
        "to": recipient_number,
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": "en_US"}, # Default language for hello_world
        },
    }

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            logger.info(f"Successfully sent 'hello_world' test message to {recipient_number}. Response: {response.json()}")
        except httpx.HTTPStatusError as e:
            logger.error(f"Failed to send WhatsApp message. Status: {e.response.status_code}, Response: {e.response.text}")

# --- Initialize FastAPI app ---
app = FastAPI()

# --- Webhook Endpoint ---
@app.post("/telegram-webhook")
async def telegram_webhook(request: Request):
    data = await request.json()
    logger.info(f"Webhook received: {data}")

    if "channel_post" not in data:
        return {"status": "ok", "message": "not a channel post, ignoring"}
    
    post = data["channel_post"]
    channel_id = post["chat"]["id"]
    message_text = post.get("text")

    if not message_text:
        return {"status": "ok", "message": "channel post has no text"}
    
    try:
        response = supabase.table("client_channels").select("is_active, users(whatsapp_number)").eq("telegram_channel_id", channel_id).single().execute()
        
        logger.info(f"Database response for channel {channel_id}: {response.data}")
        
        if not response.data:
            logger.warning(f"Received signal from unregistered channel {channel_id}.")
            return {"status": "error", "message": "channel not registered"}
        
        channel_info = response.data
        if not channel_info.get("is_active", False):
            logger.info(f"Notifications are paused for channel {channel_id}. Skipping.")
            return {"status": "ok", "message": "notifications paused"}
        
        recipient_number = channel_info.get("users", {}).get("whatsapp_number")
        if not recipient_number:
            logger.error(f"Could not find WhatsApp number for owner of channel {channel_id}. DB response was: {response.data}")
            return {"status": "error", "message": "recipient number not found"}

    except APIError as e:
        logger.error(f"Database error for channel {channel_id}: {e.message}")
        return HTTPException(status_code=500, detail="Database error")
    
    signal_data = parse_signal(message_text)
    if not signal_data:
        return {"status": "error", "message": "failed to parse signal"}

    await send_whatsapp_message(recipient_number, signal_data)
    
    return {"status": "ok", "message": "processed successfully"}

@app.get("/")
def read_root():
    return {"Hello": "World"}

