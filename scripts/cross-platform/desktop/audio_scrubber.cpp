#include "audio_scrubber.h"

#include <QMutexLocker>
#include <QtEndian>
#if QT_VERSION >= QT_VERSION_CHECK(6, 0, 0)
#include <QAudioDevice>
#include <QAudioSink>
#include <QMediaDevices>
#else
#include <QAudioDeviceInfo>
#include <QAudioOutput>
#endif

#include <algorithm>
#include <cmath>
#include <cstring>

namespace {
constexpr int SourceFrameBytes = 4;
enum class SampleType { Unsupported, Unsigned8, Int16, Int32, Float };

SampleType sampleType(const QAudioFormat &format) {
#if QT_VERSION >= QT_VERSION_CHECK(6, 0, 0)
    switch (format.sampleFormat()) {
    case QAudioFormat::UInt8: return SampleType::Unsigned8;
    case QAudioFormat::Int16: return SampleType::Int16;
    case QAudioFormat::Int32: return SampleType::Int32;
    case QAudioFormat::Float: return SampleType::Float;
    default: return SampleType::Unsupported;
    }
#else
    if (format.byteOrder() != QAudioFormat::LittleEndian) return SampleType::Unsupported;
    if (format.sampleType() == QAudioFormat::UnSignedInt && format.sampleSize() == 8) return SampleType::Unsigned8;
    if (format.sampleType() == QAudioFormat::SignedInt && format.sampleSize() == 16) return SampleType::Int16;
    if (format.sampleType() == QAudioFormat::SignedInt && format.sampleSize() == 32) return SampleType::Int32;
    if (format.sampleType() == QAudioFormat::Float && format.sampleSize() == 32) return SampleType::Float;
    return SampleType::Unsupported;
#endif
}

template<class Sample>
void appendSample(QByteArray &bytes, Sample value) {
    bytes.append(reinterpret_cast<const char *>(&value), sizeof(value));
}
}

QByteArray audioScrubSnippet(const QByteArray &pcm, qint64 firstSample, const QAudioFormat &format) {
    const qint64 sourceCount = pcm.size() / SourceFrameBytes;
    const auto type = sampleType(format);
    if (firstSample < 0 || firstSample >= sourceCount || !format.isValid() || type == SampleType::Unsupported)
        return {};
    const int rate = format.sampleRate(), channels = format.channelCount();
    const double step = double(ScrubSampleRate) / rate;
    const int count = int(std::min(ScrubSnippetSeconds * rate, std::ceil((sourceCount - firstSample) / step)));
    QByteArray snippet;
    snippet.reserve(count * format.bytesPerFrame());
    const int fadeIn = std::max(1, rate * 3 / 1000), fadeOut = std::max(1, rate * 5 / 1000);
    for (int index = 0; index < count; ++index) {
        const double position = firstSample + index * step;
        const qint64 sample = qint64(position);
        const qint64 next = std::min(sample + 1, sourceCount - 1);
        const auto read = [&](int channel) {
            const auto from = qFromLittleEndian<qint16>(pcm.constData() + sample * SourceFrameBytes + channel * 2);
            const auto to = qFromLittleEndian<qint16>(pcm.constData() + next * SourceFrameBytes + channel * 2);
            return (from + (to - from) * (position - sample)) / 32768;
        };
        const double left = read(0), right = read(1);
        const double gain = std::min({1.0, double(index) / fadeIn, double(count - index - 1) / fadeOut});
        for (int channel = 0; channel < channels; ++channel) {
            const double value = gain * (channels == 1 ? (left + right) / 2 : channel == 0 ? left : channel == 1 ? right : 0);
            switch (type) {
            case SampleType::Unsigned8: appendSample(snippet, quint8(qRound(128 + value * 127))); break;
            case SampleType::Int16: appendSample(snippet, qint16(qRound(value * 32768))); break;
            case SampleType::Int32: appendSample(snippet, qint32(qRound64(value * 2147483648.0))); break;
            case SampleType::Float: appendSample(snippet, float(value)); break;
            case SampleType::Unsupported: break;
            }
        }
    }
    return snippet;
}

AudioScrubber::AudioScrubber() = default;

AudioScrubber::~AudioScrubber() { stop(); }

bool AudioScrubber::start() {
    if (output_ && output_->error() == QAudio::NoError) return true;
    if (output_) stop();
    QAudioFormat desired;
    desired.setSampleRate(ScrubSampleRate);
    desired.setChannelCount(2);
#if QT_VERSION >= QT_VERSION_CHECK(6, 0, 0)
    const auto device = QMediaDevices::defaultAudioOutput();
    desired.setSampleFormat(QAudioFormat::Int16);
#else
    const auto device = QAudioDeviceInfo::defaultOutputDevice();
    desired.setCodec("audio/pcm");
    desired.setByteOrder(QAudioFormat::LittleEndian);
    desired.setSampleType(QAudioFormat::SignedInt);
    desired.setSampleSize(16);
#endif
    if (device.isNull()) return false;
    format_ = device.isFormatSupported(desired) ? desired : device.preferredFormat();
    if (!format_.isValid() || sampleType(format_) == SampleType::Unsupported) return false;
    silenceByte_ = sampleType(format_) == SampleType::Unsigned8 ? char(128) : 0;
    open(QIODevice::ReadOnly | QIODevice::Unbuffered);
#if QT_VERSION >= QT_VERSION_CHECK(6, 0, 0)
    output_ = std::make_unique<QAudioSink>(device, format_);
#else
    output_ = std::make_unique<QAudioOutput>(device, format_);
#endif
    // The audio server can subtract part of this request for device latency.
    output_->setBufferSize(format_.bytesForDuration(60000));
    output_->start(this);
    emit readyRead();
    return output_->error() == QAudio::NoError;
}

void AudioScrubber::stop() {
    if (output_) output_->reset();
    output_.reset();
    close();
    silence();
}

void AudioScrubber::audition(const QByteArray &pcm, qint64 firstSample) {
    if (!output_) return;
    auto snippet = audioScrubSnippet(pcm, firstSample, format_);
    const QMutexLocker lock(&mutex_);
    snippet_ = std::move(snippet);
    offset_ = 0;
}

void AudioScrubber::silence() {
    const QMutexLocker lock(&mutex_);
    snippet_.clear();
    offset_ = 0;
}

qint64 AudioScrubber::bytesAvailable() const {
    return format_.bytesForDuration(60000) + QIODevice::bytesAvailable();
}

qint64 AudioScrubber::readData(char *target, qint64 bytes) {
    const QMutexLocker lock(&mutex_);
    const auto count = std::min(bytes, qint64(snippet_.size()) - offset_);
    if (count) std::memcpy(target, snippet_.constData() + offset_, size_t(count));
    std::memset(target + count, silenceByte_, size_t(bytes - count));
    offset_ += count;
    return bytes;
}
