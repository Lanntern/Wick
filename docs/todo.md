# To do

Ideas deferred for later releases, roughly in order of value. Not promises.

## Safety
- **Finish isolating compressing and converting.** Their programs already run in the restricted worker, writing
  to a low-integrity work folder beside each original (`fileops.working_beside`). Still in Wick: Pillow, pikepdf
  and fontTools while compressing and converting (move those steps into `_decoders.py` functions that write to
  the work folder), the compare preview's encode, hardware encoders (try a low-integrity worker on NVENC, Quick
  Sync and AMF machines), and LibreOffice.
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
