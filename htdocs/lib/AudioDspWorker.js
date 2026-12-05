importScripts('AudioEngine.js');

var playbackPort;
var codec;
var resampler;
var hdResampler;
var format;

self.onmessage = function({data: message}) {
    if (message.type === 'init') {
        playbackPort = message.port;
        codec = new ImaAdpcmCodec();
        resampler = new Interpolator(message.factor);
        hdResampler = message.hdFactor ? new Interpolator(message.hdFactor) : null;
        self.postMessage({type: 'ready'});
        return;
    }
    if (message.type === 'finishRecording') {
        self.postMessage({type: 'recordingFinished'});
        return;
    }
    if (message.type !== 'audio') return;

    var nextFormat = message.compression + ':' + message.hd + ':' + message.stereo;
    if (format !== nextFormat) {
        codec.reset();
        format = nextFormat;
    }
    var interpolator = message.hd ? hdResampler : resampler;
    if (!interpolator) return;
    var samples = decodeAudioPacket(message.data, message.compression, message.stereo, codec);
    if (!samples[0].length) return;

    var pcm = interpolator.process(samples);
    playbackPort.postMessage(pcm, pcm.map(channel => channel.buffer));
    if (message.record) {
        self.postMessage({type: 'record', hd: message.hd, samples}, samples.map(channel => channel.buffer));
    }
};
