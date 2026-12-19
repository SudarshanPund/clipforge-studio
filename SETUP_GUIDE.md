# ClipForge AI — 100% Free BYOK Setup Guide

ClipForge AI runs at **$0 cost to you** because every request uses your own free keys stored privately in your browser's `localStorage`.

## Step 1: Get a Free OpenRouter API Key (Viral Moment Finder)
1. Sign up at [https://openrouter.ai](https://openrouter.ai).
2. Create an API key under **Keys → Create Key**.
3. Open **API Vault** in ClipForge and paste your key.
4. Click **Fetch Live Models** — ClipForge loads all available models and filters to **Free models** automatically (with `openrouter/free` fallback if a model hits a rate limit).

## Step 2: Set Up Your Free Modal Account ($30/mo Compute)
1. Create an account at [https://modal.com](https://modal.com) (Starter plan includes **$30/month free compute** for CPU/GPU containers; phone + card verification required).
2. Immediately open **Settings → Usage & Billing** and lock your hard caps:
   - **Workspace Budget (Usage Limit):** `$28`
   - **Spend Limit (out-of-pocket):** `$0`
   This ensures Modal stops automatically before ever charging you.
3. Open **Settings → API Tokens → Create Token** and save your Token ID and Token Secret.

## Step 3: Deploy the Clipper Backend (Once)
- **Via Google Colab (no PC needed):** Upload `deploy_to_modal.ipynb` and `modal_clipper.py` into Google Colab, paste your Modal Token ID & Secret, and run both cells.
- **Via Terminal (PC/Mac):**
  ```bash
  pip install modal
  modal token new
  modal deploy modal_clipper.py
  ```
- Copy the printed `https://<your-name>--clipforge-auto-clipper-api.modal.run` URL and paste it into ClipForge's **API Vault**.

## Step 4: Clip Automatically
Paste any YouTube, Twitch, or Kick link, pick your framing (`Smart 9:16` or `Gameplay Split-Screen`) and caption style (`Word-Pop Karaoke`, `Clean Pill`, `Minimal`, or `None`), and click **Generate Shorts**. ClipForge only downloads the exact 30–60 second slices — never the full 3–5 hour stream.
