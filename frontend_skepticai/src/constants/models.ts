import { AIModel, ModelId } from '../types.ts';

export const AVAILABLE_MODELS: AIModel[] = [
  {
    id: 'gemini-2.5-flash',
    name: 'Gemini 2.5 Flash',
    provider: 'Google',
    description: 'Fast, balanced reasoning and factual recall with low-latency generation.',
    contextWindow: '1M tokens',
    tag: 'Google DeepMind',
    badgeColor: 'bg-blue-500/15 text-blue-400 border-blue-500/30',
    iconName: 'gemini'
  },
  {
    id: 'gemini-3.1-flash-lite',
    name: 'Gemini 3.1 Flash-Lite',
    provider: 'Google',
    description: 'Ultra-lightweight Gemini model tuned for rapid responses and verification.',
    contextWindow: '1M tokens',
    tag: 'Google DeepMind',
    badgeColor: 'bg-sky-500/15 text-sky-400 border-sky-500/30',
    iconName: 'gemini'
  },
  {
    id: 'nvidia/nemotron-3.5-super-vl-120b-a12b',
    name: 'Nemotron 3.5 Super 120B (NVIDIA NIM)',
    provider: 'NVIDIA',
    description: '120B MoE (12B active) model on NVIDIA NIM for strong factual synthesis.',
    contextWindow: '128k tokens',
    tag: 'NVIDIA NIM',
    badgeColor: 'bg-emerald-500/15 text-emerald-400 border-emerald-500/30',
    iconName: 'cpu'
  },
  {
    id: 'nvidia/nemotron-3.5-lightning-30b-a3b',
    name: 'Nemotron 3.5 Lightning 30B (NVIDIA NIM)',
    provider: 'NVIDIA',
    description: 'Ultra-fast 30B MoE (3B active) model on NVIDIA NIM for low-latency chat.',
    contextWindow: '128k tokens',
    tag: 'NVIDIA NIM',
    badgeColor: 'bg-teal-500/15 text-teal-400 border-teal-500/30',
    iconName: 'cpu'
  },
];

export const DEFAULT_MODEL_ID: ModelId = 'gemini-2.5-flash';

export const PIPELINE_STEPS = [
  { id: 0, label: 'Response generated', detail: 'LLM completion received' },
  { id: 1, label: 'Extracting factual claims', detail: 'Decomposing response into atomic verifiable claims' },
  { id: 2, label: 'Checking retrieved evidence', detail: 'Querying web search index concurrently' },
  { id: 3, label: 'Evaluating claims vs evidence', detail: 'Parallel multi-model verification & local NLI graph' },
  { id: 4, label: 'Calculating confidence & calibration', detail: 'Synthesizing aggregate reliability metric' },
];
