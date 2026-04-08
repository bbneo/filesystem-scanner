#brew install libmagic
conda create -n fs-agent \
  python=3.11 \
  -c conda-forge \
  python-magic \
  pillow \
  mutagen \
  -y
