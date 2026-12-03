#!/bin/bash

cd "$(dirname "$0")"

if [ -f .env.local ]; then
  export $(grep -v '^#' .env.local | tr -d '\r' | xargs)
else
  echo "Error: .env.local file not found!"
  exit 1
fi

PREFIX=""
if [ -n "$CONTAINER_NAME_PREFIX" ]; then
  PREFIX="${CONTAINER_NAME_PREFIX}_"
fi

EXPERIMENT_NAME=${EXPERIMENT_NAME-$(date +"%Y_%m_%d_%H_%M")}
EXECUTION_FOLDER=${EXECUTION_FOLDER-${EXECUTIONS_DIR:-$PWD/executions}/$EXPERIMENT_NAME}
OUTPUT_FOLDER=$EXECUTION_FOLDER/output
MERGE_ANALYSIS_FOLDER=$EXECUTION_FOLDER/mergeAnalysisOutput
IMAGE_NAME="${PREFIX}replication_env:latest"

THREADS=${THREADS-1}
UNTIL_DATE=${UNTIL_DATE:-2026-07-09}

LANGUAGES=${LANGUAGES:-"java rust js go python"}
INPUT_REPOS_DIR=${INPUT_REPOS_DIR:-input/githubGreatestHits/repos}
if [ ! -d "$INPUT_REPOS_DIR" ]; then
  echo "Input folder not found: $INPUT_REPOS_DIR"
  exit 1
fi
for lang in $LANGUAGES; do
  case $lang in
    java|rust|js|go|python) ;;
    *) echo "Unknown language: $lang (use: java rust js go python)"; exit 1 ;;
  esac
done

EXECUTIONS_FLAG=""
if [ -n "$MERGE_EXECUTIONS" ]; then
  if ! [[ "$MERGE_EXECUTIONS" =~ ^[0-9]+$ ]] || [ "$MERGE_EXECUTIONS" -lt 1 ]; then
    echo "Invalid MERGE_EXECUTIONS: $MERGE_EXECUTIONS (use a positive integer)"
    exit 1
  fi
  EXECUTIONS_FLAG="--merge-executions $MERGE_EXECUTIONS"
fi

mkdir -p $OUTPUT_FOLDER
mkdir -p $MERGE_ANALYSIS_FOLDER
mkdir -p $EXECUTION_FOLDER/clonedRepositories

ANALYSIS_REPO_FLAG=""
if [ -n "$GITHUB_REPOSITORY" ]; then
  ANALYSIS_REPO_FLAG="-ar $GITHUB_REPOSITORY"
fi

docker build --pull -t "$IMAGE_NAME" .

echo "========================================"
echo "Experiment Name: $EXPERIMENT_NAME"
echo "Results will be saved to: $EXECUTION_FOLDER"
echo "Threads per run: $THREADS"
echo "Languages: $LANGUAGES"
echo "Merge commits until: $UNTIL_DATE"
echo "Input projects: $INPUT_REPOS_DIR"
echo "Merge executions per scenario: ${MERGE_EXECUTIONS:-6 (default)}"
echo "Builds repository: ${GITHUB_REPOSITORY:-None}"
echo "Docker image name: $IMAGE_NAME"
echo "========================================"

LIMIT_ARGS=""
if [ -n "$DOCKER_CPUS" ]; then LIMIT_ARGS="$LIMIT_ARGS --cpus=$DOCKER_CPUS"; fi
if [ -n "$DOCKER_MEMORY" ]; then LIMIT_ARGS="$LIMIT_ARGS --memory=$DOCKER_MEMORY"; fi
if [ -n "$DOCKER_CPUSET" ]; then LIMIT_ARGS="$LIMIT_ARGS --cpuset-cpus=$DOCKER_CPUSET"; fi

DOCKER_ARGS="--rm $LIMIT_ARGS \
  -e HOST_USER_ID=$(id -u) \
  -e HOST_GROUP_ID=$(id -g) \
  -v $PWD/input:/opt/miningframework/input \
  -v $PWD/vendor:/opt/miningframework/dependencies \
  -v $MERGE_ANALYSIS_FOLDER:/opt/miningframework/mergeAnalysisOutput \
  -v $EXECUTION_FOLDER/clonedRepositories:/opt/miningframework/clonedRepositories \
  -v $OUTPUT_FOLDER:/opt/miningframework/output \
  $IMAGE_NAME"

for lang in $LANGUAGES; do
  case $lang in
    java)
      echo "Starting Java Mining..."
      docker run $DOCKER_ARGS miningframework -i injectors.GenericMergeModuleJava -u "$UNTIL_DATE" -t $THREADS -k -e .java -a "${GITHUB_ACCESS_KEY}" $ANALYSIS_REPO_FLAG $EXECUTIONS_FLAG $INPUT_REPOS_DIR/java.csv mergeAnalysisOutput/java
      ;;
    rust)
      echo "Starting Rust Mining..."
      docker run $DOCKER_ARGS miningframework -i injectors.GenericMergeModule -u "$UNTIL_DATE" -t $THREADS -k -e .rs -a "${GITHUB_ACCESS_KEY}" $ANALYSIS_REPO_FLAG $EXECUTIONS_FLAG $INPUT_REPOS_DIR/rs.csv mergeAnalysisOutput/rust
      ;;
    js)
      echo "Starting Javascript Mining..."
      docker run $DOCKER_ARGS miningframework -i injectors.GenericMergeModule -u "$UNTIL_DATE" -t $THREADS -k -e .js -a "${GITHUB_ACCESS_KEY}" $ANALYSIS_REPO_FLAG $EXECUTIONS_FLAG $INPUT_REPOS_DIR/js.csv mergeAnalysisOutput/js
      ;;
    go)
      echo "Starting Go Mining..."
      docker run $DOCKER_ARGS miningframework -i injectors.GenericMergeModule -u "$UNTIL_DATE" -t $THREADS -k -e .go -a "${GITHUB_ACCESS_KEY}" $ANALYSIS_REPO_FLAG $EXECUTIONS_FLAG $INPUT_REPOS_DIR/go.csv mergeAnalysisOutput/go
      ;;
    python)
      echo "Starting Python Mining..."
      docker run $DOCKER_ARGS miningframework -i injectors.GenericMergeModule -u "$UNTIL_DATE" -t $THREADS -k -e .py -a "${GITHUB_ACCESS_KEY}" $ANALYSIS_REPO_FLAG $EXECUTIONS_FLAG $INPUT_REPOS_DIR/py.csv mergeAnalysisOutput/python
      ;;
    *)
      echo "Unknown language: $lang (use: java rust js go python)"
      exit 1
      ;;
  esac
done

echo "All Experiments Finished Successfully!"