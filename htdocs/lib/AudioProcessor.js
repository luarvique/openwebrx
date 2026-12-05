class OwrxAudioProcessor extends AudioWorkletProcessor {
    constructor(options){
        super(options);
        // initialize ringbuffer, make sure it aligns with the expected buffer size of 128
        this.bufferSize = Math.round(options.processorOptions.maxBufferSize / 128) * 128;
        this.audioBuffer = [ new Float32Array(this.bufferSize), new Float32Array(this.bufferSize) ];
        this.inPos = 0;
        this.outPos = 0;
        this.samplesProcessed = 0;
        this.stereo = false;
        this.underrunBlocks = 0;
        this.hasAudio = false;
        this.dspPort = null;
        this.port.addEventListener('message', ({data}) => {
            if (typeof data === 'string') {
                if (JSON.parse(data).cmd === 'getStats') this.reportStats();
            } else if (Array.isArray(data)) {
                this.enqueue(data);
            } else if (data.cmd === 'attachDsp' || data.cmd === 'detachDsp') {
                if (this.dspPort) this.dspPort.close();
                this.dspPort = data.port || null;
                if (this.dspPort) {
                    this.dspPort.onmessage = ({data: pcm}) => this.enqueue(pcm);
                }
            }
        });
        this.port.addEventListener('messageerror', console.error);
        this.port.start();
    }
    enqueue(channels) {
        const stereo = channels.length > 1;
        if (stereo !== this.stereo) {
            this.inPos = this.outPos;
            this.stereo = stereo;
        }
        // Reserve one slot so full and empty remain distinguishable.
        const count = Math.min(channels[0].length, this.bufferSize - this.remaining() - 1);
        if (count <= 0) return;
        const first = Math.min(count, this.bufferSize - this.inPos);
        channels.forEach((channel, index) => {
            this.audioBuffer[index].set(channel.subarray(0, first), this.inPos);
            if (count > first) {
                this.audioBuffer[index].set(channel.subarray(first, count), 0);
            }
        });
        this.inPos = (this.inPos + count) % this.bufferSize;
        this.hasAudio = true;
    }
    process(inputs, outputs) {
        if (this.remaining() < 128) {
            if (this.hasAudio) this.underrunBlocks++;
            outputs[0].forEach(output => output.fill(0));
            return true;
        }
        outputs[0].forEach((output, i) => {
            output.set(this.audioBuffer[this.stereo? i:0].subarray(this.outPos, this.outPos + 128));
        });
        this.outPos = (this.outPos + 128) % this.bufferSize;
        this.samplesProcessed += 128;
        return true;
    }
    remaining() {
        const mod = (this.inPos - this.outPos) % this.bufferSize;
        if (mod >= 0) return mod;
        return mod + this.bufferSize;
    }
    reportStats() {
        this.port.postMessage(JSON.stringify({
            buffersize: this.remaining(),
            underrunBlocks: this.underrunBlocks,
            samplesProcessed: this.samplesProcessed
        }));
        this.samplesProcessed = 0;
    }
}

registerProcessor('openwebrx-audio-processor', OwrxAudioProcessor);
