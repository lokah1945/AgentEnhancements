# Fine-Tuning Foundation for Local LLM

This directory provides the foundation for future fine-tuning of local models for capability selection.

## Structure

```
finetuning/
├── configs/          # Training configuration templates
├── scripts/          # Training and evaluation scripts
├── datasets/         # Prepared datasets (gitignored)
├── checkpoints/      # Model checkpoints (gitignored)
├── adapters/         # LoRA/QLoRA adapters (gitignored)
└── exports/          # Exported models for Ollama import (gitignored)
```

## Data Format

Training data follows the capability selection schema:

```json
{
  "prompt": "Task description + catalog cards",
  "completion": {
    "decision": "selected",
    "items": [{"id": "skill:postgresql-optimization", "required": true, "reason": "query optimization"}],
    "queries": [],
    "reason": "Task requires SQL query analysis"
  }
}
```

## Dataset Preparation

1. Collect (prompt, completion) pairs from real usage
2. Validate against `capability-selection.schema.json`
3. Split train/eval (80/20)
4. Remove PII/secrets
5. Human review for quality

## Training (External Tools)

Ollama is a runtime/model manager, not a training engine. Use external tools:

- **Hugging Face TRL** - for SFT/DPO/RLHF
- **Axolotl** - for LoRA/QLoRA fine-tuning
- **Unsloth** - for fast training

Example with Axolotl:
```yaml
# configs/axolotl_config.yaml
model: "google/functiongemma-270m"
datasets:
  - path: "datasets/capability_selection.jsonl"
    type: "chat_template"
lora_r: 16
lora_alpha: 32
learning_rate: 2e-4
num_epochs: 3
```

## Model Import to Ollama

After training, export and import to Ollama:

```bash
# Export merged model
python -m unsloth export --model_path ./checkpoints --output ./exports/merged

# Create Modelfile
cat > Modelfile <<EOF
FROM ./exports/merged
SYSTEM "..."
PARAMETER temperature 0
EOF

# Import to Ollama
ollama create ae-selector:custom -f Modelfile
```

## Evaluation

Before deploying a fine-tuned model:
1. Run compatibility assessment (`ollama_provider.py --assess`)
2. Compare against baseline on held-out eval set
3. Verify structured output validity
4. Check latency and resource usage
5. Human approval required

## Safety

- Never auto-deploy fine-tuned models
- Always evaluate on capability selection tasks
- Maintain audit trail of training data
- Opt-in only for data collection