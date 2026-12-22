# Meshy image-to-GLB for Modly

1. Copy this `meshy` folder into Modly's configured extensions directory, so the manifest is at `<extensions directory>/meshy/manifest.json`.
2. Set `MESHY_API_KEY` in the environment used to launch Modly, then restart Modly from that environment. Keep your API key private.
3. Select **Meshy** for image-to-3D generation. No local model download is needed. Leave **Generate Texture** on for a textured GLB, or switch it off for geometry only. Modly saves the result in the selected collection.

This is an opt-in extension and does not replace your selected local generator. Running Meshy uploads the input image to `api.meshy.ai` under your Meshy account and uses your API credits. Only submit images you are allowed to share. Canceling in Modly stops local waiting; a task already submitted to Meshy may continue and use credits.

Meshy v2 uses the latest standard geometry model and, when textures are enabled, the `meshy-7` texture model.
