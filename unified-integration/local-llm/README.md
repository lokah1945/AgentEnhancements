# Local LLM for Adaptive Preflight Mode 3

This directory contains the prompt templates, schemas, profiles, and Modelfiles for Adaptive Preflight Mode 3 (Local LLM via Ollama).

## Directory Structure

```
local-llm/
├── README.md                    # This file
├── .gitignore                   # Git ignore for runtime files
├── prompts/                     # Prompt templates (source-controlled)
│   ├── system.md                # System prompt for capability selector
│   ├── intent-extraction.md     # Intent extraction template
│   └── capability-selection.md  # Capability selection template (one function call)
├── schemas/                     # JSON schemas (source-controlled)
│   ├── intent.schema.json       # Intent extraction schema
│   └── capability-selection.schema.json  # Capability selection schema
├── profiles/                    # Resource profiles (source-controlled)
│   └── cpu-default.json         # Default CPU-only profile
├── modelfiles/                  # Ollama Modelfile templates (source-controlled)
│   └── FunctionGemma.Modelfile  # FunctionGemma modelfile template
└── finetuning/                  # Fine-tuning foundation
    ├── README.md                # Fine-tuning guide
    ├── configs/                 # Training config templates
    └── scripts/                 # Training/eval scripts
```

## Source-Controlled vs Runtime Files

**Source-controlled (committed to git):**
- Prompt templates
- JSON schemas
- Default profiles
- Modelfile templates
- Documentation

**Runtime/User-generated (gitignored):**
- Model weights (managed by Ollama)
- Custom profiles
- Fine-tuning datasets, checkpoints, adapters
- Evaluation results
- Cache files

## Quick Start

1. Install Ollama: `curl -fsSL https://ollama.com/install.sh | sh`
2. Start Ollama: `ollama serve`
3. Pull default model: `ollama pull qwen3:0.6b`
4. Configure Mode 3 in `ui.api.json`:
   ```json
   "preflight": {
     "mode": 3,
     "provider": "ollama",
     "endpoint": "http://127.0.0.1:11434",
     "model": "qwen3:0.6b",
     "device": "cpu",
     "context_length": 2048,
     "max_output_tokens": 128
   }
   ```

## Recommended Models

| Model | Size | Use Case |
|-------|------|----------|
| qwen3:0.6b | ~400MB | Default - 5/8 valid within the 15 s hook deadline on CPU (median 10 s) |
| hf.co/ajvikram/toolcall-2b-gguf:Q4_K_M | ~1.3GB | Always valid, but 34-62 s on CPU (GPU only) |
| functiongemma:270m | ~150MB | Fast, but returned invalid arguments in testing (0/4) |
| gemma3:270m | ~170MB | Good structured output |
| qwen2.5:0.5b | ~350MB | Lightweight |

## CPU-Only Deployment

Default profile targets:
- RAM: ~1 GB (model + KV cache + overhead)
- Context: 1024 tokens
- Output: 256 tokens
- Threads: 2
- Parallel requests: 1

## Security

- Ollama binds to localhost only (`127.0.0.1:11434`)
- No API keys required for local inference
- No credentials in prompts (redacted by AE)
- Model cannot execute shell commands
- All capability IDs validated against AE registry

## Fine-Tuning

See `finetuning/README.md` for the fine-tuning foundation. Note that Ollama is a runtime/model manager, not a training engine. Use external tools (Hugging Face TRL, Axolotl, Unsloth) for training, then import the resulting model to Ollama.