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
- Quality measures on the GPU (libvmaf_cuda / vmaf_vulkan); a fixed quality for grainy content once there are
  measurements on real grainy films to set it from.
- Benchmark the number of parts encoded side by side and a full GPU pipeline on real machines.
- Probe encodes start cold: without a lead-in their worst score runs about 0.1-0.2 VMAF below the final encode's
  (libx265, noisy 720p); a 2 s lead-in closes it but makes probing ~75% slower, so they stay slightly cautious.

## Distribution
- Microsoft Store (MSIX).
- Submit the Claude extension to Anthropic's directory (packaging/mcp/DIRECTORY.md); let the extension find the
  Store version.

## App
- Translations.
