#pragma once

#include <QAudioFormat>
#include <QIODevice>
#include <QMutex>

#include <memory>

#if QT_VERSION >= QT_VERSION_CHECK(6, 0, 0)
class QAudioSink;
#else
class QAudioOutput;
#endif

inline constexpr int ScrubSampleRate = 48000;
inline constexpr double ScrubSnippetSeconds = 0.080;

QByteArray audioScrubSnippet(const QByteArray &pcm, qint64 firstSample, const QAudioFormat &format);

class AudioScrubber : public QIODevice {
public:
    AudioScrubber();
    ~AudioScrubber() override;
    bool start();
    void stop();
    void audition(const QByteArray &pcm, qint64 firstSample);
    void silence();

    bool isSequential() const override { return true; }
    qint64 bytesAvailable() const override;

protected:
    qint64 readData(char *target, qint64 bytes) override;
    qint64 writeData(const char *, qint64) override { return -1; }

private:
    QAudioFormat format_;
    char silenceByte_ = 0;
    QMutex mutex_;
    QByteArray snippet_;
    qint64 offset_ = 0;
#if QT_VERSION >= QT_VERSION_CHECK(6, 0, 0)
    std::unique_ptr<QAudioSink> output_;
#else
    std::unique_ptr<QAudioOutput> output_;
#endif
};
