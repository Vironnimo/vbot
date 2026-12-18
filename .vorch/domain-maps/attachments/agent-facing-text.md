# Attachments Agent-facing text

Why each sentence of the Agent-facing text the Attachments domain owns exists: the dependency error and the note `PreparedImage.note` (`core/attachments/images.py`) that Chat adds to the path note of an image copy the converter changed. Rules for this file: `.vorch/workflows/domain-map-workflow.md` -> Agent-facing text.

| Text | Reason |
| --- | --- |
| `[For the current Model, {note}.]` | Identifies the final copy after upload compression, a wire repair or Messages size adjustment. The adjacent path note describes the earlier preparation and can carry different dimensions. |
| `a converted copy was prepared as {media_type}` | Identifies the prepared format without claiming the Model has seen the pixels. Request limits can still omit the copy and keep this path note. |
| `The server could not load the library needed to process this image.` | A missing decoder affects this server. Requesting another copy of the same input would repeat the failure. |
| `resized from ... to ... pixels to fit the destination limits` | The Model needs the shown copy's dimensions when interpreting image coordinates; reduction can be required by dimensions or encoded size. The surrounding note states that the original file is unchanged. |
| `16-bit grayscale was reduced to 8 bits` | A copy can merge close shades, including when a transparent PNG must be resized to fit. This tells the Model why the shown copy cannot establish subtle brightness differences in the original. |
| `lossy compression was used, so fine details may be reduced` | Re-encoding can obscure small text even when both dimensions stay unchanged. The warning distinguishes lossy JPEG and WebP copies from lossless format changes. |
