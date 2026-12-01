#pragma once

#include <QString>
#include <QWidget>

#include <functional>
#include <vector>

struct TimelineClip {
    int start;
    int end;
    QString path;
};

struct TimelineTrack {
    bool video;
    int number;
    std::vector<TimelineClip> clips;
};

class TimelineView : public QWidget {
public:
    explicit TimelineView(QWidget *parent = nullptr);

    void setProject(int frameCount, double frameRate, std::vector<TimelineTrack> tracks);
    void setPosition(int frame);
    std::function<void(int)> seek;

protected:
    void paintEvent(QPaintEvent *) override;
    void mousePressEvent(QMouseEvent *event) override;
    void mouseMoveEvent(QMouseEvent *event) override;

private:
    double frameX(int frame) const;
    void seekAt(int x);

    std::vector<TimelineTrack> tracks_;
    int frameCount_ = 0;
    int position_ = 0;
    double fps_ = 30;
};
