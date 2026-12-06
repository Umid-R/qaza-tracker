-- Run once in the Supabase SQL editor before scripts/gifs_to_stickers.py.
-- Adds the column the script writes each converted sticker's file_id into.
alter table public.gifs add column if not exists sticker_file_id text;
