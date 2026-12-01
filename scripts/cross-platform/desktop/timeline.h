#pragma once

#include <QString>
#include <QWidget>

#include <functional>
#include <vector>

struct TimelineClip {
    int start;
    int end;
    QString id;
    QString path;
};

struct TimelineTrack {
    bool video;
    int number;
    bool locked;
    std::vector<TimelineClip> clips;
};

class TimelineView : public QWidget {
public:
    explicit TimelineView(QWidget *parent = nullptr);

    void setProject(int frameCount, double frameRate, std::vector<TimelineTrack> tracks);
    void setPosition(int frame);
    void setRange(int start, int end);
    QString selectedClip() const { return selected_; }
    bool canEditSelection() const { return !selected_.isEmpty() && !selectionLocked_; }
    void clearSelection();
    std::function<void(int)> seek;
    std::function<void()> selectionChanged;

protected:
    void paintEvent(QPaintEvent *) override;
    void mousePressEvent(QMouseEvent *event) override;
    void mouseMoveEvent(QMouseEvent *event) override;

private:
    double frameX(int frame) const;
    int frameAt(int x) const;
    void seekAt(int x);

    std::vector<TimelineTrack> tracks_;
    int frameCount_ = 0;
    int position_ = 0;
    double fps_ = 30;
    QString selected_;
    bool selectionLocked_ = false;
    bool hasProject_ = false;
    int in_ = -1;
    int out_ = -1;
};
