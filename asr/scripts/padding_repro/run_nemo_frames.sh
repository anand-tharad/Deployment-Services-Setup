# NeMo frame-level reference (masks end padding). Edit paths/model; manifest wavs already carry the 160 ms start pad.
source /home/user1/ASR_new/repos/Speech/.venv/bin/activate
cd /home/user1/ASR_new/frame_debug_v2_blanks/tail30
CUDA_VISIBLE_DEVICES= python /home/user1/ASR_new/repos/Speech/examples/asr/asr_cache_aware_streaming/speech_to_text_cache_aware_streaming_frame_infer.py model_path=/home/user1/nmt/indic-translate-stream/scripts/FastConformer-Transducer-BPE-Prompt-Streaming-new-2.nemo dataset_manifest=manifest_s160.jsonl target_lang=hi-IN "att_context_size=[56,6]" print_frames=false frame_output_path=nemo_frames output_path=nemo_out > nemo.log 2>&1
echo "exit=$?" > nemo_status.txt
