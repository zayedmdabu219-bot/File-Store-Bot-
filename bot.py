
import os
import logging
import random
import string
import asyncio
from dotenv import load_dotenv
from pyrogram import Client, filters, enums
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, CallbackQuery
from pymongo import MongoClient
from flask import Flask
from threading import Thread
from datetime import datetime, timedelta, timezone

# --- Flask Web Server ---
flask_app = Flask(__name__)

@flask_app.route('/')
def index():
    return "Bot is alive!", 200

def run_flask():
    port = int(os.environ.get('PORT', 8080))
    flask_app.run(host='0.0.0.0', port=port)


# --- Basic Logging ---
logging.basicConfig(level=logging.INFO)

# --- Environment Variables Load ---
load_dotenv()

# --- Configuration ---
API_ID = int(os.environ.get("API_ID"))
API_HASH = os.environ.get("API_HASH")
BOT_TOKEN = os.environ.get("BOT_TOKEN")
MONGO_URI = os.environ.get("MONGO_URI")
LOG_CHANNEL = int(os.environ.get("LOG_CHANNEL"))

# Admin Configuration
ADMIN_IDS_STR = os.environ.get("ADMIN_IDS", "")
ADMINS = [int(admin_id.strip()) for admin_id in ADMIN_IDS_STR.split(',') if admin_id]


# --- Database Setup ---
try:
    client = MongoClient(MONGO_URI)
    db = client['file_link_bot']
    files_collection = db['files']
    settings_collection = db['settings']
    logging.info("MongoDB Connected Successfully!")
except Exception as e:
    logging.error(f"MongoDB সংযোগে সমস্যা: {e}")
    exit()


# --- Pyrogram Client ---
app = Client(
    "FileLinkBot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN
)


# --- Helper Functions ---
def generate_random_string(length=6):
    return ''.join(random.choices(string.ascii_lowercase + string.digits, k=length))


async def get_bot_mode() -> str:
    setting = settings_collection.find_one({"_id": "bot_mode"})
    if setting:
        return setting.get("mode", "public")

    settings_collection.update_one(
        {"_id": "bot_mode"},
        {"$set": {"mode": "public"}},
        upsert=True
    )
    return "public"


# --- Auto Delete Function ---
async def auto_delete_messages(chat_id, message_ids, delete_at):
    try:
        now = datetime.now(timezone.utc)
        delay = (delete_at - now).total_seconds()

        if delay > 0:
            await asyncio.sleep(delay)

        try:
            await app.delete_messages(
                chat_id=chat_id,
                message_ids=message_ids
            )
            logging.info(f"Auto delete successful: {message_ids}")

        except Exception as e:
            logging.error(f"Auto delete error: {e}")

    except Exception as e:
        logging.error(f"Auto delete task error: {e}")


# --- Restore Auto Delete Tasks After Restart ---
async def restore_auto_delete_tasks():
    try:
        now = datetime.now(timezone.utc)

        pending_messages = list(
            db['auto_delete'].find({})
        )

        for record in pending_messages:
            delete_at = record['delete_at']

            if delete_at.tzinfo is None:
                delete_at = delete_at.replace(tzinfo=timezone.utc)

            asyncio.create_task(
                auto_delete_messages(
                    record['chat_id'],
                    record['message_ids'],
                    delete_at
                )
            )

        logging.info(
            f"Restored {len(pending_messages)} auto delete tasks."
        )

    except Exception as e:
        logging.error(f"Restore auto delete error: {e}")


# --- Bot Command Handlers ---

@app.on_message(filters.command("start") & filters.private)
async def start_handler(client: Client, message: Message):

    if len(message.command) > 1:
        file_id_str = message.command[1]

        file_record = files_collection.find_one({"_id": file_id_str})

        if file_record:
            try:
                warning_msg = await message.reply(
                    "⚠️ **অটো ডিলিট সতর্কবার্তা!**\n\n"
                    "এই ভিডিওটি ১০ মিনিট পর স্বয়ংক্রিয়ভাবে ডিলিট হয়ে যাবে।\n\n"
                    "প্রয়োজন হলে নির্ধারিত সময়ের মধ্যেই দেখে নিন।"
                )

                video_msg = await client.copy_message(
                    chat_id=message.from_user.id,
                    from_chat_id=LOG_CHANNEL,
                    message_id=file_record['message_id'],
                    protect_content=True
                )

                delete_at = datetime.now(timezone.utc) + timedelta(minutes=10)

                delete_record = {
                    "chat_id": message.from_user.id,
                    "message_ids": [
                        warning_msg.id,
                        video_msg.id
                    ],
                    "delete_at": delete_at
                }

                result = db['auto_delete'].insert_one(delete_record)

                asyncio.create_task(
                    auto_delete_messages(
                        message.from_user.id,
                        [warning_msg.id, video_msg.id],
                        delete_at
                    )
                )

                # Delete database record after scheduled deletion
                async def cleanup_record():
                    delay = max(
                        0,
                        (delete_at - datetime.now(timezone.utc)).total_seconds()
                    )
                    await asyncio.sleep(delay + 5)
                    db['auto_delete'].delete_one(
                        {"_id": result.inserted_id}
                    )

                asyncio.create_task(cleanup_record())

            except Exception as e:
                await message.reply(
                    f"❌ দুঃখিত! ফাইল পাঠানোর সময় একটি সমস্যা হয়েছে।\n"
                    f"`Error: {e}`"
                )
        else:
            await message.reply(
                "🤔 ফাইলটি খুঁজে পাওয়া যায়নি! হয়তো লিংকটি ভুল অথবা মুছে ফেলা হয়েছে।"
            )

    else:
        await message.reply(
            "**হ্যালো! আমি একটি File-to-Link বট।**\n\n"
            "আমাকে যেকোনো ফাইল পাঠান, আমি আপনাকে একটি শেয়ারযোগ্য লিংক তৈরি করে দেব।"
        )


@app.on_message(
    filters.private &
    (filters.document | filters.video | filters.photo | filters.audio)
)
async def file_handler(client: Client, message: Message):

    bot_mode = await get_bot_mode()

    if bot_mode == "private" and message.from_user.id not in ADMINS:
        await message.reply(
            "😔 দুঃখিত! বর্তমানে শুধু Admin-রাই ফাইল আপলোড করতে পারবেন।"
        )
        return

    status_msg = await message.reply(
        "⏳ অনুগ্রহ করে অপেক্ষা করুন, ফাইল আপলোড হচ্ছে...",
        quote=True
    )

    try:
        forwarded_message = await message.forward(LOG_CHANNEL)

        file_id_str = generate_random_string()

        files_collection.insert_one({
            '_id': file_id_str,
            'message_id': forwarded_message.id
        })

        bot_username = (await client.get_me()).username

        share_link = f"https://t.me/{bot_username}?start={file_id_str}"

        await status_msg.edit_text(
            f"✅ লিংক সফলভাবে তৈরি হয়েছে!\n\n"
            f"🔗 আপনার লিংক: `{share_link}`",
            disable_web_page_preview=True
        )

    except Exception as e:
        logging.error(f"ফাইল পরিচালনায় সমস্যা: {e}")

        await status_msg.edit_text(
            f"❌ সমস্যা হয়েছে!\n\n"
            f"দুঃখিত, আবার চেষ্টা করুন।\n"
            f"`Details: {e}`"
        )


@app.on_message(filters.command("settings") & filters.private)
async def settings_handler(client: Client, message: Message):

    if message.from_user.id not in ADMINS:
        await message.reply(
            "❌ এই কমান্ড ব্যবহার করার অনুমতি আপনার নেই।"
        )
        return

    current_mode = await get_bot_mode()

    public_button = InlineKeyboardButton(
        "🌍 Public (সবার জন্য)",
        callback_data="set_mode_public"
    )

    private_button = InlineKeyboardButton(
        "🔒 Private (শুধু Admin)",
        callback_data="set_mode_private"
    )

    keyboard = InlineKeyboardMarkup([
        [public_button],
        [private_button]
    ])

    await message.reply(
        f"⚙️ **বট সেটিংস**\n\n"
        f"বর্তমানে বটের ফাইল আপলোড মোড **{current_mode.upper()}**।\n\n"
        f"**Public:** যে কেউ ফাইল পাঠিয়ে লিংক তৈরি করতে পারবে।\n"
        f"**Private:** শুধু Admin-রা ফাইল আপলোড করতে পারবেন।\n\n"
        f"নতুন মোড নির্বাচন করুন:",
        reply_markup=keyboard
    )


@app.on_callback_query(filters.regex(r"^set_mode_"))
async def set_mode_callback(client: Client, callback_query: CallbackQuery):

    if callback_query.from_user.id not in ADMINS:
        await callback_query.answer(
            "অনুমতি নেই!",
            show_alert=True
        )
        return

    new_mode = callback_query.data.split("_")[2]

    settings_collection.update_one(
        {"_id": "bot_mode"},
        {"$set": {"mode": new_mode}},
        upsert=True
    )

    await callback_query.answer(
        f"বটের মোড সফলভাবে {new_mode.upper()} করা হয়েছে!",
        show_alert=True
    )

    public_button = InlineKeyboardButton(
        "🌍 Public (সবার জন্য)",
        callback_data="set_mode_public"
    )

    private_button = InlineKeyboardButton(
        "🔒 Private (শুধু Admin)",
        callback_data="set_mode_private"
    )

    keyboard = InlineKeyboardMarkup([
        [public_button],
        [private_button]
    ])

    await callback_query.message.edit_text(
        f"⚙️ **বট সেটিংস**\n\n"
        f"✅ বটের বর্তমান মোড **{new_mode.upper()}** করা হয়েছে।\n\n"
        f"নতুন মোড নির্বাচন করুন:",
        reply_markup=keyboard
    )


# --- Bot Start ---
if __name__ == "__main__":

    if not ADMINS:
        logging.warning(
            "সতর্কতা: ADMIN_IDS সেট করা হয়নি। Settings কমান্ড কাজ করবে না।"
        )

    logging.info("Flask Web Server চালু হচ্ছে...")

    flask_thread = Thread(target=run_flask)
    flask_thread.start()

    logging.info("বট চালু হচ্ছে...")

    async def main():
        await app.start()

        await restore_auto_delete_tasks()

        logging.info("Bot started successfully!")

        await asyncio.Event().wait()

    app.run(main())


    logging.info("বট বন্ধ হয়েছে।")
    
