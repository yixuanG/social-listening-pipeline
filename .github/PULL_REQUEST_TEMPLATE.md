## 改了什么

## 为什么改

关联的任务单：#

## 怎么验证的

- [ ] `uv run pytest`通过
- [ ] `uv run ruff check .`通过
- [ ] `uv run python scripts/check_no_data.py`通过
- [ ] 涉及真实采集的改动：写明在哪个平台、用多少条视频实际跑过

## 有没有动到共用的部分

- [ ] 没有改统一数据格式（`models.py`）和库结构（`db.py`）
- [ ] 改了，已把`SCHEMA_VERSION`加一，旧库迁移办法如下：
