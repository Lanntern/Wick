# To do

Ideas deferred for later releases, roughly in order of value. Not promises.

## Safety
- **Isolate compressing and converting.** Scans (ffprobe, picture details), metadata, previews, thumbnails,
  Broken Files, Similar Photos and quality checks already read files in a restricted worker (`wick/sandbox.py`,
  `tools.run(untrusted=True)`). Still in Wick itself: the encoders and Pillow while compressing and converting.
  They write results next to the originals, which a low-integrity process can't: each job would need a work
  folder beside the original labelled low integrity (`S:(ML;OICI;NW;;;LW)`), its encoders run from a worker
  into it, and the verified result moved out by Wick (a rename on the same drive).
- **Code signing** (removes the "Windows protected your PC" warning). Keep the certificate in a GitHub
  environment that needs approval before a workflow can use it.

## Video
- GPU film-grain path (nlmeans_vulkan + NVENC + grav1synth); better denoising before encoding.
- Quality measures on the GPU; fewer probe encodes per scene; a fixed quality for grainy content.
- Close the gap between the probe encodes' quality and the final encode's.
- Benchmark the number of parts encoded side by side; a full GPU pipeline; pausing between parts.

## Distribution
- Microsoft Store (MSIX).
- Submit the Claude extension to Anthropic's directory (packaging/mcp/DIRECTORY.md); let the extension find the
  Store version.

## App
- Translations.
