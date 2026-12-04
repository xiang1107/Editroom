#include "audio_scrubber.h"

#include <QtEndian>

namespace {
void check(bool condition, const char *message) {
    if (!condition) qFatal("%s", message);
}
}

int main() {
    const int frames = ScrubSampleRate / 5;
    QByteArray pcm(frames * 4, '\0');
    for (int frame = 0; frame < frames; ++frame) {
        const bool firstHalf = frame < frames / 2;
        qToLittleEndian<qint16>(firstHalf ? 12000 : 0, pcm.data() + frame * 4);
        qToLittleEndian<qint16>(firstHalf ? 0 : -16000, pcm.data() + frame * 4 + 2);
    }

    QAudioFormat format;
    format.setSampleRate(ScrubSampleRate);
    format.setChannelCount(2);
#if QT_VERSION >= QT_VERSION_CHECK(6, 0, 0)
    format.setSampleFormat(QAudioFormat::Int16);
#else
    format.setCodec("audio/pcm");
    format.setByteOrder(QAudioFormat::LittleEndian);
    format.setSampleType(QAudioFormat::SignedInt);
    format.setSampleSize(16);
#endif
    const auto left = audioScrubSnippet(pcm, 0, format);
    check(left.size() == ScrubSnippetSeconds * ScrubSampleRate * 4, "Incorrect stereo snippet length");
    check(qFromLittleEndian<qint16>(left.constData()) == 0 &&
          qFromLittleEndian<qint16>(left.constData() + left.size() - 4) == 0, "Padded snippet edges can click");
    check(qFromLittleEndian<qint16>(left.constData() + 800) == 12000 &&
          qFromLittleEndian<qint16>(left.constData() + 802) == 0, "The stereo snippet mixed channels");

    format.setSampleRate(24000);
    format.setChannelCount(1);
    const auto mono = audioScrubSnippet(pcm, frames / 2, format);
    check(mono.size() == ScrubSnippetSeconds * 24000 * 2, "Unexpected snippet duration at another device rate");
    check(qFromLittleEndian<qint16>(mono.constData() + 200) == -8000, "Mono output lost the source channel");
    check(audioScrubSnippet(pcm, frames - 1, format).size() == 2 && audioScrubSnippet(pcm, frames, format).isEmpty(),
          "The snippet read past the end of the rendered audio");
}
