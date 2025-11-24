import os
import logging
import re
import httpx
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatMemberStatus
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    ConversationHandler,
    CallbackQueryHandler,
    filters,
)
from supabase import create_client, Client
from postgrest.exceptions import APIError

# --- Basic Setup ---
logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)
load_dotenv()

# --- Environment Variable Loading ---
TELEGRAM_TOKEN = os.getenv("TELEGRAM_DELIVERY_BOT_TOKEN")
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN")
WHATSAPP_PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID")
SIGNAL_SECRET = os.getenv("SIGNAL_SECRET", "ACME_SIGNAL:")
# The full public URL of your server (e.g., from ngrok or your cloud provider)
WEBHOOK_URL = os.getenv("WEBHOOK_URL")

if not all([TELEGRAM_TOKEN, SUPABASE_URL, SUPABASE_KEY, WHATSAPP_TOKEN, WHATSAPP_PHONE_NUMBER_ID, WEBHOOK_URL]):
    raise ValueError("One or more essential environment variables are missing (including WEBHOOK_URL).")

# --- Supabase Connection ---
try:
    supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
    logger.info("Successfully connected to Supabase.")
except Exception as e:
    logger.error(f"Failed to connect to Supabase: {e}")
    exit()

# --- Conversation States ---
GETTING_NUMBER, CONFIRMING_NUMBER = range(2)
CONFIRMING_DELETE = 1
SETTINGS_MENU, MANAGE_CHANNELS_MENU = range(2, 4)
GETTING_CHANNEL_INFO = 1

# --- PTB Handlers and Bot Logic ---

async def get_user_record(user_id: int):
    """Fetches a user record from the database."""
    try:
        response = supabase.table("users").select("id, whatsapp_number").eq("telegram_id", user_id).single().execute()
        return response.data
    except APIError: return None
    except Exception as e:
        logger.error(f"Database error while fetching user {user_id}: {e}")
        return None

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Sends a welcome message."""
    user = update.effective_user
    welcome_message = (
        f"Hello {user.first_name}! 👋\n\n"
        "Welcome to the ACME Signal Delivery Service.\n\n"
        "<b>Process:</b>\n"
        "1. Use /subscribe to link your WhatsApp number.\n"
        "2. Create a private Telegram Channel.\n"
        "3. Add this bot as an Administrator to your channel.\n"
        "4. Add the Generator Bot as an Admin with 'Post Messages' rights.\n"
        "5. Use /register_channel here in our private chat to link your channel.\n\n"
        "<b>Available Commands:</b>\n"
        "• /settings - Update number or manage channels.\n"
        "• /unsubscribe - Delete your data.\n"
        "• /help - Show this message again."
    )
    await update.message.reply_html(welcome_message)

async def subscribe_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    existing_user = await get_user_record(user.id)
    if existing_user:
        await update.message.reply_text(f"You are already subscribed. Use /settings to manage your account.")
        return ConversationHandler.END
    await update.message.reply_text("Please send your WhatsApp number (e.g., +919876543210).\nSend /cancel to stop.")
    return GETTING_NUMBER

async def get_number(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    phone_number = update.message.text
    if not re.match(r"^\+\d{10,15}$", phone_number):
        await update.message.reply_text("That format seems incorrect. Please try again, starting with '+' (e.g., +919876543210).")
        return GETTING_NUMBER
    context.user_data['phone_number'] = phone_number
    keyboard = [[InlineKeyboardButton("✅ Yes, Save", callback_data="save_number"), InlineKeyboardButton("✏️ Edit", callback_data="edit_number")], [InlineKeyboardButton("❌ Cancel", callback_data="cancel_sub")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    await update.message.reply_text(f"You entered: <b>{phone_number}</b>\nIs this correct?", reply_markup=reply_markup, parse_mode='HTML')
    return CONFIRMING_NUMBER

async def handle_number_confirmation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    user = query.from_user
    choice = query.data
    if choice == "edit_number":
        await query.edit_message_text("Okay, please send the correct number.")
        return GETTING_NUMBER
    if choice == "cancel_sub":
        await query.edit_message_text("Process canceled.")
        context.user_data.clear()
        return ConversationHandler.END
    phone_number = context.user_data.get('phone_number')
    try:
        supabase.table("users").upsert({"telegram_id": user.id, "whatsapp_number": phone_number}, on_conflict="telegram_id").execute()
        await query.edit_message_text("✅ Your phone number has been saved successfully!")
        context.user_data.clear()
        return ConversationHandler.END
    except APIError as e:
        logger.error(f"Failed to save/update number for user {user.id}: {e.message}")
        await query.edit_message_text("❌ A database error occurred. Please try again.")
        return ConversationHandler.END

async def register_channel_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    if not await get_user_record(user.id):
        await update.message.reply_text("You must /subscribe first before registering a channel.")
        return ConversationHandler.END
    await update.message.reply_text("To register your channel, please **forward a message** from it to me here.\n\nSend /cancel to stop.")
    return GETTING_CHANNEL_INFO

async def handle_channel_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    chat_info = None
    if update.message.forward_origin and update.message.forward_origin.type == 'channel':
        chat_info = update.message.forward_origin.chat
    elif update.message.forward_from_chat and update.message.forward_from_chat.type == 'channel':
        chat_info = update.message.forward_from_chat
    
    if not chat_info:
        await update.message.reply_text("I could not identify a channel from that message. Please **forward a message** directly from the channel.")
        return GETTING_CHANNEL_INFO

    try:
        bot_member = await context.bot.get_chat_member(chat_id=chat_info.id, user_id=context.bot.id)
        if bot_member.status != ChatMemberStatus.ADMINISTRATOR:
            await update.message.reply_text("I am not an administrator in that channel. Please add me as an admin and try again.")
            return ConversationHandler.END
        user_record = await get_user_record(user.id)
        supabase.table("client_channels").insert({"telegram_channel_id": chat_info.id, "user_id": user_record['id']}).execute()
        await update.message.reply_text(f"✅ Success! The channel '{chat_info.title}' is now linked to your account.")
        return ConversationHandler.END
    except APIError as e:
        if e.code == "23505": await update.message.reply_text("This channel is already registered.")
        else: await update.message.reply_text("A database error occurred.")
        return ConversationHandler.END
    except Exception as e:
        logger.error(f"Error during channel registration for user {user.id}: {e}")
        await update.message.reply_text("An unexpected error occurred. Please try again.")
        return ConversationHandler.END

async def settings_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    if not await get_user_record(user.id):
        await update.message.reply_text("You are not subscribed yet. Please use /subscribe first.")
        return ConversationHandler.END
    keyboard = [[InlineKeyboardButton("✏️ Update Phone Number", callback_data="update_number")], [InlineKeyboardButton("🔔 Manage Channels", callback_data="manage_channels")], [InlineKeyboardButton("Done", callback_data="close_settings")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    await update.message.reply_text("<b>Settings Menu</b>", reply_markup=reply_markup, parse_mode='HTML')
    return SETTINGS_MENU

async def settings_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    choice = query.data
    if choice == "update_number":
        await query.edit_message_text("Please send your new WhatsApp number (e.g., +919876543210).")
        return GETTING_NUMBER
    elif choice == "manage_channels":
        return await manage_channels_menu(update, context)
    elif choice == "close_settings":
        await query.edit_message_text("Settings closed.")
        return ConversationHandler.END

async def manage_channels_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    user = query.from_user
    try:
        user_record = await get_user_record(user.id)
        response = supabase.table("client_channels").select("id, telegram_channel_id, is_active").eq("user_id", user_record['id']).execute()
        channels = response.data
    except (APIError, TypeError, AttributeError) as e:
        logger.error(f"Failed to fetch channels for user {user.id}: {e}")
        await query.edit_message_text("Could not fetch your channel information.")
        return SETTINGS_MENU
    if not channels:
        keyboard = [[InlineKeyboardButton("⬅️ Back to Settings", callback_data="back_to_settings")]]
        await query.edit_message_text("You haven't registered any channels yet.", reply_markup=InlineKeyboardMarkup(keyboard))
        return MANAGE_CHANNELS_MENU
    keyboard = []
    for channel in channels:
        try:
            chat = await context.bot.get_chat(channel['telegram_channel_id'])
            channel_name = chat.title
        except Exception:
            channel_name = f"ID: {channel['telegram_channel_id']}"
        status_emoji = "✅ Active" if channel['is_active'] else "⏸️ Paused"
        callback = f"toggle_channel_{channel['id']}_{'pause' if channel['is_active'] else 'resume'}"
        keyboard.append([InlineKeyboardButton(f"{channel_name} ({status_emoji})", callback_data=callback)])
    keyboard.append([InlineKeyboardButton("⬅️ Back to Settings", callback_data="back_to_settings")])
    await query.edit_message_text("Select a channel to pause or resume WhatsApp notifications:", reply_markup=InlineKeyboardMarkup(keyboard))
    return MANAGE_CHANNELS_MENU

async def toggle_channel_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    _, channel_id, action = query.data.split("_")
    new_status = True if action == "resume" else False
    try:
        supabase.table("client_channels").update({"is_active": new_status}).eq("id", channel_id).execute()
        logger.info(f"User {query.from_user.id} set channel {channel_id} to {'active' if new_status else 'paused'}.")
    except APIError as e:
        logger.error(f"Failed to update channel {channel_id} status: {e.message}")
    return await manage_channels_menu(update, context)

async def back_to_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    keyboard = [[InlineKeyboardButton("✏️ Update Phone Number", callback_data="update_number")], [InlineKeyboardButton("🔔 Manage Channels", callback_data="manage_channels")], [InlineKeyboardButton("Done", callback_data="close_settings")]]
    await update.callback_query.edit_message_text("<b>Settings Menu</b>", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode='HTML')
    return SETTINGS_MENU

async def unsubscribe_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await get_user_record(update.effective_user.id):
        await update.message.reply_text("You are not currently subscribed.")
        return ConversationHandler.END
    keyboard = [[InlineKeyboardButton("‼️ Yes, Delete My Data", callback_data="confirm_delete"), InlineKeyboardButton("No, Keep My Account", callback_data="cancel_delete")]]
    await update.message.reply_text("Are you sure? This will permanently delete your data.", reply_markup=InlineKeyboardMarkup(keyboard))
    return CONFIRMING_DELETE

async def handle_delete_confirmation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    if query.data == "cancel_delete":
        await query.edit_message_text("Unsubscribe canceled.")
        return ConversationHandler.END
    try:
        supabase.table("users").delete().eq("telegram_id", query.from_user.id).execute()
        logger.info(f"Successfully deleted data for user {query.from_user.id}.")
        await query.edit_message_text("You have been successfully unsubscribed.")
    except APIError as e:
        logger.error(f"Failed to delete user {query.from_user.id}: {e.message}")
        await query.edit_message_text("❌ A database error occurred.")
    return ConversationHandler.END

async def cancel_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Generic cancel function for all conversations."""
    await update.message.reply_text("Process canceled.")
    context.user_data.clear()
    return ConversationHandler.END

async def block_command_in_conv(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Informs the user they are in a process and must cancel first."""
    await update.message.reply_text("You are currently in a process. Please finish it or use /cancel to exit before starting a new command.")

# --- Server Logic ---
def parse_signal(message_text: str) -> dict | None:
    logger.info(f"Attempting to parse signal: '{message_text}'")
    signal_type_match = re.search(r"\b(BUY|SELL|LONG|SHORT)\b", message_text, re.IGNORECASE)
    pair_match = re.search(r"\b([A-Z]{3,6}/?[A-Z]{3,6})\b", message_text, re.IGNORECASE)
    price_match = re.search(r"(?:price|at|@)\s*([\d.]+)", message_text, re.IGNORECASE)
    timeframe_match = re.search(r"(?:timeframe|tf)\s*(\w+)", message_text, re.IGNORECASE)
    if all([signal_type_match, pair_match, price_match, timeframe_match]):
        parsed_data = {"type": signal_type_match.group(1).upper(), "pair": pair_match.group(1).upper().replace('/', ''), "price": price_match.group(1), "timeframe": timeframe_match.group(1)}
        logger.info(f"Successfully parsed signal: {parsed_data}")
        return parsed_data
    logger.warning(f"Failed to parse signal text: '{message_text}'")
    return None

async def send_whatsapp_message(recipient_number: str, signal_data: dict):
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
            "language": {"code": "en_US"} # Default language for hello_world
        },
    }
    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            logger.info(f"Successfully sent '{template_name}' test message to {recipient_number}.")
        except httpx.HTTPStatusError as e:
            logger.error(f"Failed to send WhatsApp message. Status: {e.response.status_code}, Response: {e.response.text}")

# --- Unified Application Setup ---
ptb_app = Application.builder().token(TELEGRAM_TOKEN).build()

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(f"Setting webhook to {WEBHOOK_URL}/telegram-webhook")
    await ptb_app.bot.set_webhook(url=f"{WEBHOOK_URL}/telegram-webhook", allowed_updates=Update.ALL_TYPES)
    async with ptb_app:
        await ptb_app.start()
        yield
        await ptb_app.stop()
        logger.info("Removing webhook...")
        await ptb_app.bot.delete_webhook()
        logger.info("Webhook removed.")

app = FastAPI(lifespan=lifespan)

@app.post("/telegram-webhook")
async def telegram_webhook(request: Request):
    data = await request.json()
    update = Update.de_json(data, ptb_app.bot)
    await ptb_app.process_update(update)

    if "channel_post" in data:
        post = data["channel_post"]
        channel_id = post["chat"]["id"]
        message_text = post.get("text")
        if message_text and message_text.strip().startswith(SIGNAL_SECRET):
            clean_message_text = message_text.strip().replace(SIGNAL_SECRET, "", 1).strip()
            try:
                response = supabase.table("client_channels").select("is_active, users(whatsapp_number)").eq("telegram_channel_id", channel_id).single().execute()
                if response.data and response.data.get("is_active"):
                    recipient_number = response.data.get("users", {}).get("whatsapp_number")
                    signal_data = parse_signal(clean_message_text)
                    if recipient_number and signal_data:
                        await send_whatsapp_message(recipient_number, signal_data)
            except APIError as e:
                logger.error(f"DB error during signal forwarding for channel {channel_id}: {e.message}")
    return {"status": "ok"}

@app.get("/")
def read_root():
    return {"status": "alive"}

# --- Add all handlers to the PTB Application ---
command_blocker = MessageHandler(filters.COMMAND, block_command_in_conv)

subscribe_conv = ConversationHandler(
    entry_points=[CommandHandler("subscribe", subscribe_start)],
    states={
        GETTING_NUMBER: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_number)],
        CONFIRMING_NUMBER: [CallbackQueryHandler(handle_number_confirmation)],
    }, fallbacks=[CommandHandler("cancel", cancel_flow), command_blocker])

unsubscribe_conv = ConversationHandler(
    entry_points=[CommandHandler("unsubscribe", unsubscribe_start)],
    states={CONFIRMING_DELETE: [CallbackQueryHandler(handle_delete_confirmation)]}, fallbacks=[command_blocker])

register_channel_conv = ConversationHandler(
    entry_points=[CommandHandler("register_channel", register_channel_start)],
    states={
        GETTING_CHANNEL_INFO: [MessageHandler(filters.FORWARDED & ~filters.COMMAND, handle_channel_input)]
    }, fallbacks=[CommandHandler("cancel", cancel_flow), command_blocker])

settings_conv = ConversationHandler(
    entry_points=[CommandHandler("settings", settings_start)],
    states={
        SETTINGS_MENU: [CallbackQueryHandler(settings_choice)],
        GETTING_NUMBER: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_number)],
        CONFIRMING_NUMBER: [CallbackQueryHandler(handle_number_confirmation)],
        MANAGE_CHANNELS_MENU: [
            CallbackQueryHandler(back_to_settings, pattern="^back_to_settings$"),
            CallbackQueryHandler(toggle_channel_status, pattern="^toggle_channel_")
        ]
    }, fallbacks=[CommandHandler("cancel", cancel_flow), command_blocker])

ptb_app.add_handler(subscribe_conv)
ptb_app.add_handler(unsubscribe_conv)
ptb_app.add_handler(register_channel_conv)
ptb_app.add_handler(settings_conv)
ptb_app.add_handler(CommandHandler("start", start))
ptb_app.add_handler(CommandHandler("help", start))

