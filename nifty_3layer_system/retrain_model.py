"""Retrain ML model with new 113-feature set"""
import pandas as pd
import numpy as np
import warnings
warnings.filterwarnings('ignore')
from loguru import logger

import sys
from pathlib import Path
sys.path.append(str(Path(__file__).parent))

logger.info("=" * 70)
logger.info("RETRAINING MODEL WITH NEW FEATURE SET (113 features)")
logger.info("=" * 70)

# Step 1: Load raw training data
df = pd.read_csv("models/training_data.csv", index_col=0, parse_dates=True)
logger.info(f"Loaded training data: {len(df)} rows, {len(df.columns)} cols")
logger.info(f"Target distribution: UP={int((df.target==1).sum())}, DOWN={int((df.target==-1).sum())}")

# Step 2: Generate new features
from ml_models.feature_engineer import FeatureEngineer
fe = FeatureEngineer()
df_featured = fe.generate_all_features(df)
feature_cols = fe.get_feature_columns()
logger.info(f"Generated {len(feature_cols)} features, {len(df_featured)} rows after dropna")

# Verify all feature columns exist
missing = [c for c in feature_cols if c not in df_featured.columns]
if missing:
    logger.error(f"MISSING FEATURES: {missing}")
    sys.exit(1)

# Save featured data
df_featured.to_csv("models/featured_data.csv")
logger.info("Saved featured_data.csv")

# Step 3: Train model
from ml_models.model_trainer import ModelTrainer
trainer = ModelTrainer()
X_train, X_test, y_train, y_test = trainer.prepare_data(df_featured, feature_cols)
trainer.train_model(X_train, y_train)
metrics = trainer.evaluate_model(X_test, y_test)
trainer.show_top_features(top_n=15)
model_path = trainer.save_model()

acc = metrics['accuracy'] * 100
logger.info("=" * 70)
logger.info(f"RETRAINING COMPLETE | Accuracy: {acc:.1f}%")
logger.info("=" * 70)
