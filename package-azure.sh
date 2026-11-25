#!/bin/sh
set -eu

if [ "$#" -ne 1 ]; then
    printf '%s\n' "Usage: sh package-azure.sh /absolute/path/to/new-deployment.zip" >&2
    exit 1
fi
archive=$1
case "$archive" in
    /*.zip) ;;
    *)
        printf '%s\n' "Use an absolute output path ending in .zip." >&2
        exit 1
        ;;
esac
if [ -e "$archive" ]; then
    printf '%s\n' "Output already exists; choose a new archive path." >&2
    exit 1
fi

cd "$(dirname "$0")"
FILES="app.py app_logging.py analysis_reports.py data_story.py desktop_files.py excel_assistant.py forecasting.py \
    parquet_assistant.py parquet_store.py predict_api.py predictive.py predictive_connectors.py predictive_deep.py \
    predictive_export.py predictive_insights.py predictive_scheduler.py predictive_store.py validation.py \
    private_workspace.py live_data.py mailer.py ocr.py privacy.py sql_assistant.py storage.py workbook_builder.py \
    powerbi.py requirements.txt startup.sh static/app.css static/app.js static/story.css static/story.js \
    static/monogram.png static/sidebar.css static/theme.js static/progress.js static/upload.js static/workspace.css \
    static/predict.css static/predict.js static/dashboards.js static/dashboards.css static/vendor/powerbi.min.js \
    templates/index.html templates/owner.html templates/story.html templates/dashboards.html templates/predict.html"
for file in $FILES; do
    if [ ! -f "$file" ] || [ -L "$file" ]; then
        printf 'Required deployment file is missing or a symlink: %s\n' "$file" >&2
        exit 1
    fi
done

# shellcheck disable=SC2086
zip -q "$archive" $FILES
printf 'Deployment archive created: %s\n' "$archive"
