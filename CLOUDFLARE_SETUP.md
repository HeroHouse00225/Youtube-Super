# Cloudflare Workers AI setup

This project uses Cloudflare Workers AI for fresh script generation. It does not
contain a static script bank and does not fall back to Gemini or another paid API.

## Required GitHub repository secrets

Add these under **Settings → Secrets and variables → Actions → New repository secret**:

- `CLOUDFLARE_ACCOUNT_ID`
- `CLOUDFLARE_API_TOKEN`
- `PIXABAY_API_KEY`
- `YT_TOKEN_JSON`

Do not paste API tokens into chat, source files, or screenshots.

## Cloudflare setup

1. Create/sign in to a Cloudflare account.
2. Open **Workers AI** in the dashboard and choose **Use REST API**.
3. Create a Workers AI API token. Use the Cloudflare-provided token template, or ensure it has Workers AI Read and Workers AI Edit permissions.
4. Copy the Account ID and token into the two GitHub secrets above.
5. Keep the account on the **Workers Free** plan. Do not select Workers Paid, add prepaid credits, or enable paid billing for this project.

Default model: `@cf/google/gemma-4-26b-a4b-it`. Cloudflare's model catalog and free-plan availability can change. If this model is no longer available on Workers Free, the workflow stops; it does not switch to a paid model.

Cloudflare currently documents 10,000 Neurons/day on Workers Free. If the daily free allocation is exhausted, further requests fail. The workflow deliberately does not upgrade or use a paid fallback. This is today's published policy, not a guarantee that Cloudflare will keep the same terms for six months.

## Schedule and privacy

The workflow schedules two runs per day at 6:00 PM and 10:00 PM India time. The four categories rotate using `state.json`. YouTube privacy defaults to `private`; keep it that way during testing.

Use **Actions → Make and upload a video → Run workflow** with `dry_run=true` to build a test video without uploading it. Once the generated video looks right, run with `dry_run=false`; it still uploads privately unless you deliberately change the repository variable `YT_PRIVACY`.

## Important limitations

- A successful script-generation API call cannot be tested until you create the Cloudflare account and add its secrets.
- Edge TTS and Pixabay are third-party services; their availability and terms can change.
- Two daily videos require two successful scheduled GitHub Actions runs. GitHub may delay scheduled workflows.
- Review each video for quality, rights, and YouTube policy compliance before making it public.
