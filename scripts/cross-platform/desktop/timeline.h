#pragma once

#include <QHash>
#include <QJsonObject>
#include <QSet>
#include <QTimer>
#include <QVector>
#include <QString>
#include <QStringList>
#include <QWidget>

#include <functional>
#include <optional>
#include <vector>

struct TimelineClip {
    int start;
    int end;
    QString id;
    QString name;
    bool offline;
    double gain;
    double duration;
    double fadeIn;
    double fadeOut;
    QString fadeInCurve;
    QString fadeOutCurve;
    QString kind;
    QJsonObject titleStyle;
    QJsonObject framing;
    QJsonObject transition;
    QJsonObject grade;
    QJsonObject hueSaturation;
    QJsonObject levels;
    QJsonObject greenScreen;
    QJsonObject mask;
    QJsonObject dropShadow;
    bool canTransition;
    bool linked;
    bool canMatchSequence;
    bool frozen;
    double speed;
    bool reversed;
    QJsonObject ramp;
    double sourceStart;
    double sourceEnd;
    QString waveformKey;
    QString linkId;
    QJsonObject voiceIsolation;
    bool voiceIsolationReady;
    QString sourceColorMode;
};

struct TimelineTrack {
    bool video;
    int number;
    bool locked;
    bool removable;
    bool enabled;
    bool hidden;
    bool muted;
    bool solo;
    QString id;
    double gain;
    QString duckUnder;
    double duckDB;
    std::vector<TimelineClip> clips;
};

struct TimelineMarker {
    QString id;
    int frame;
    QString name;
    QString tint;
};

class TimelineView : public QWidget {
public:
    explicit TimelineView(QWidget *parent = nullptr);

    void setProject(int frameCount, double frameRate, std::vector<TimelineTrack> tracks,
                    std::vector<TimelineMarker> markers);
    QList<QPair<QString, QString>> missingWaveforms() const;
    void receiveWaveforms(const QList<QPair<QString, QString>> &batch, const QJsonObject &peaks);
    void setPosition(int frame);
    void setSkimPosition(std::optional<int> frame);
    void setRange(int start, int end);
    void zoom(double factor);
    void zoomToFit();
    void setFirstVisibleFrame(int frame);
    std::function<void(int first, int visible, int total)> viewChanged;
    void setStickyEdges(bool enabled) { stickyEdges_ = enabled; }
    void setSnapping(bool enabled) { snapping_ = enabled; }
    QString selectedClip() const { return selection_.value(0); }
    const QStringList &selectedClips() const { return selection_; }
    bool hasMultipleClipGroups() const { return selection_.size() > 1; }
    const std::vector<TimelineTrack> &tracks() const { return tracks_; }
    bool canEditSelection() const { return !selection_.isEmpty() && !selectionLocked_; }
    bool canCloseAllGaps() const;
    bool canRippleTrim(int frame) const;
    const TimelineClip *selectedClipOfKind(bool video, bool includeLocked = false) const;
    void clearSelection();
    void selectAll();
    void selectClip(const QString &id);
    void selectClips(const QStringList &ids);
    std::function<void(int)> seek;
    std::function<void(int)> scrubAudio;
    std::function<void(std::optional<int>)> skim;
    std::function<void()> selectionChanged;
    std::function<void(int, const QString &, const QString &)> moveSelection;
    std::function<void(bool, int)> trimSelection;
    std::function<void(const QString &)> editMarker;
    std::function<void(const QString &, int)> moveMarker;
    std::function<void(bool, int)> moveRangeEdge;
    std::function<void(const TimelineTrack &, const QPoint &, int)> trackMenu;

protected:
    void paintEvent(QPaintEvent *) override;
    void mousePressEvent(QMouseEvent *event) override;
    void mouseMoveEvent(QMouseEvent *event) override;
    void mouseDoubleClickEvent(QMouseEvent *event) override;
    void mouseReleaseEvent(QMouseEvent *event) override;
    void wheelEvent(QWheelEvent *event) override;
    void leaveEvent(QEvent *event) override;
    void contextMenuEvent(QContextMenuEvent *event) override;

private:
    struct ClipDrag {
        QString anchor;
        int row;
        int start;
        QPoint press;
        double pressFrame;
        int target;
        int targetRow;
        bool group;
        bool toggleOnClick;
        bool active = false;
        bool valid = true;
        bool canceled = false;
    };

    struct MarkerDrag {
        QString id;
        int start;
        int target;
        QPoint press;
        double pressFrame;
        bool active = false;
    };

    struct EdgeDrag {
        bool head;
        int edge;
        int length;
        int pressX;
        double pressFrame;
        int offset = 0;
        bool active = false;
    };

    struct MarqueeDrag {
        QPoint press;
        double firstFrame;
        QStringList base;
        QRectF bounds;
        bool active = false;
    };

    struct RangeDrag {
        bool inPoint;
        int target;
    };

    const TimelineMarker *markerAt(const QPoint &point) const;
    std::optional<bool> rangeEdgeAt(const QPoint &point) const;
    const TimelineClip *clipAt(int row, int x) const;
    std::optional<bool> trimEdgeAt(const TimelineClip &clip, int x) const;
    void updateMarkerDrag(const QPoint &point, Qt::KeyboardModifiers modifiers);
    int visibleFrames() const;
    int laneWidth() const;
    double frameX(double frame) const;
    double frameAt(int x) const;
    double horizontalFrames(int distance) const;
    int rowAt(int y) const;
    void seekAt(int x, Qt::KeyboardModifiers modifiers);
    void updateDrag(const QPoint &point, Qt::KeyboardModifiers modifiers);
    int movedRow(int row) const;
    void updateEdgeDrag(int x, Qt::KeyboardModifiers modifiers);
    void updateMarquee(const QPoint &point);
    void updateRangeDrag(int x, Qt::KeyboardModifiers modifiers);
    void updatePointerDrag(const QPoint &point, Qt::KeyboardModifiers modifiers);
    int dragScrollStep(int x) const;
    void scrollWhileDragging();
    void toggleClip(const TimelineClip &clip);
    double snapAdjustment(const QVector<double> &candidates, Qt::KeyboardModifiers modifiers, int pixels,
                          bool includePlayhead, const QString &excludedMarker = {},
                          const QSet<QString> *excludedClips = nullptr);

    std::vector<TimelineTrack> tracks_;
    QHash<QString, QVector<int>> waveforms_;
    std::vector<TimelineMarker> markers_;
    int frameCount_ = 0;
    int firstVisibleFrame_ = 0;
    int zoomedFrames_ = 0;
    double wheelFrameRemainder_ = 0;
    int position_ = 0;
    std::optional<int> skimPosition_;
    double fps_ = 30;
    QStringList selection_;
    QSet<QString> highlightedClips_;
    std::optional<ClipDrag> drag_;
    std::optional<EdgeDrag> edgeDrag_;
    std::optional<MarkerDrag> markerDrag_;
    std::optional<MarqueeDrag> marquee_;
    std::optional<RangeDrag> rangeDrag_;
    std::optional<int> snapLine_;
    QTimer dragScroll_;
    QPoint dragPoint_;
    Qt::KeyboardModifiers dragModifiers_;
    bool scrubbing_ = false;
    bool selectionLocked_ = false;
    bool hasProject_ = false;
    bool stickyEdges_ = false;
    bool snapping_ = true;
    int in_ = -1;
    int out_ = -1;
};
