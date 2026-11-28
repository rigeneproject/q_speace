"""Q-SPEACE — Quantum Super Planetary Entità Autonoma Cibernetica.

Quantum layer for the SPEACE organism: numpy quantum kernel, EDD-CVT
(ILF + Cosmic Viruses), fractal QCA, earth-signal feed, energy cost model
and a quantum orchestrator. See progetto_q_speace_linee_guida.md.


Public names are resolved lazily (PEP 562, T268-02): ``import q_speace`` no longer
imports every subpackage; ``from q_speace import X`` loads only the module that defines X.
"""

from __future__ import annotations

import importlib
from typing import Any

# submodule -> public names re-exported at package level
_EXPORTS: dict[str, tuple[str, ...]] = {
    "aacm": (
        "ContractSpec",
        "DAGNodeSpec",
        "EdgeGrowthProposal",
        "EdgeKind",
        "EntropyBoundedUCB1Gating",
        "ExecutionTicket",
        "FieldConstraint",
        "GraphEdgePruner",
        "PortEdge",
        "ProposalOnlyEdgeGrower",
        "TypedComputationalDAG",
    ),
    "bcel": ("BCELCatalog",),
    "bridge": ("SimulatedSensorAdapter", "SimulatedSensorReading", "run_coro_isolated"),
    "earth_feed": ("EarthFeed", "EarthSignals"),
    "edd_cvt": (
        "CosmicVirusOptimizer",
        "CVConfig",
        "CVStrategySelector",
        "InformationalLogicalField",
        "MIPResult",
        "compute_mip_integration",
    ),
    "fractal_qca": ("FractalQCA",),
    "fractal_qca_cascade": (
        "FractalQCACascade",
        "LevelSignature",
        "MacroLevel",
        "experiment_cross_scale",
        "qi_bridge_cqasm",
    ),
    "genome": ("QuantumGeneSet",),
    "metabolism": (
        "DiffusiveBudgetAllocator",
        "GapJunctionLink",
        "HomeostaticChannel",
        "HomeostaticODEController",
        "HomeostaticSnapshot",
        "PlasticAstrocyteSyncytium",
        "QuantumCostModel",
        "QuantumOperation",
        "RegionalAstrocyteNode",
    ),
    "neural_agent": (
        "BenchmarkComparisonResult",
        "ClassicalBaselineAgent",
        "SemanticNeuralBackend",
        "SPEACENeuralAgent",
        "build_complex_ab_workload",
        "run_ab_neural_benchmark",
    ),
    "orchestrator": ("QuantumOrchestrator", "TickReport"),
    "quantum": (
        "BrainQuantumCircuit",
        "EntangledPair",
        "EntanglementRegistry",
        "GateType",
        "MeasurementResult",
        "QuantumBrainSimulator",
        "QuantumGates",
        "QuantumNeuralBridge",
        "QuantumState",
    ),
    "radio": (
        "BeamformingConfig",
        "ComplianceFilter",
        "ComplianceResult",
        "DigitalTwinRF",
        "DigitalTwinRFConfig",
        "MetasurfaceConfig",
        "MetasurfaceController",
        "NullSDR",
        "RadioEmulator",
        "RegulatoryLimits",
        "RFComponentModel",
        "SDRFrontend",
        "SpectrumSensor",
        "WavefrontModulator",
    ),
    "routing": (
        "CostAwareRouter",
        "CostRouteSpec",
        "GOAPAction",
        "GOAPPlanner",
        "HypothesisEntry",
        "HypothesisStack",
        "UtilityDriveSystem",
    ),
    "schumann": ("run_schumann", "schumann_circuit"),
    "self_improvement_cortex": (
        "AdaptiveLevel",
        "AdaptiveLevelRegistry",
        "AgentProposal",
        "DigitalDNAAgent",
        "DNAMutationRecord",
        "EpigeneticEngine",
        "EpigeneticMarker",
        "EpigeneticState",
        "EpigeneticTag",
        "EpistemicAuditResult",
        "EpistemicProposalAuditor",
        "EvolutionaryMemory",
        "EvolutionCouncil",
        "EvolutionOrchestrator",
        "HarnessUpdate",
        "ILFAgent",
        "ILFRegulator",
        "MemoryAgent",
        "MemoryEntry",
        "MutationAgent",
        "MutationRegistry",
        "MutationVerdict",
        "NeurogenesisPipeline",
        "NeuroscienceAgent",
        "NewModuleSpec",
        "OrganismObserver",
        "PatchCycleResult",
        "PhysiologicalProfile",
        "QAOASelector",
        "QuantumEvolutionEngine",
        "QuantumKernelClassifier",
        "QuantumOracle",
        "ReconsolidationWindow",
        "ReusableSkill",
        "RLAgent",
        "RollbackManager",
        "RollbackPlan",
        "SafetyAgent",
        "SandboxedPatchCycle",
        "SelfImprovementCortex",
        "SkillLibrary",
        "SoftwareArchitect",
        "WeightUpdate",
    ),
    "spiking": (
        "CausalEdge",
        "CognitiveRegime",
        "CriticalityController",
        "CriticalityState",
        "HomeodynaBalanceController",
        "HomeodynaEvaluation",
        "KineticaRegimeController",
        "RegimeConfig",
        "RegimeTransition",
        "RelationEdge",
        "StructuralCausalDAG",
        "SymbolicGraphReasoner",
        "TDMMaintenanceScheduler",
        "TDMScheduleTick",
        "spike_temporal_asymmetry",
    ),
    "spiking_brain": (
        "ActionDegradationGate",
        "BatchRoleDeliberationCodec",
        "CortexReport",
        "CycleObservation",
        "CyclePrediction",
        "CycleSurprise",
        "EpistemicAssessment",
        "HTTPSpikingBrainClient",
        "HystereticLoadBalancer",
        "LoadSnapshot",
        "MyelinatedPath",
        "MyelinationRegistry",
        "ObservationDigest",
        "SemanticEpisodicMemory",
        "SpikingBrainCortex",
        "StructuralPredictiveCoder",
        "StubSpikingBrain",
        "StubSpikingBrainV2",
        "ThinkResult",
        "TruthEngine",
        "embed_text_hashed",
        "make_spiking_brain",
    ),
}
_NAME_TO_MODULE: dict[str, str] = {
    name: module for module, names in _EXPORTS.items() for name in names
}

__all__ = list(_NAME_TO_MODULE)


def __getattr__(name: str) -> Any:
    module = _NAME_TO_MODULE.get(name)
    if module is not None:
        value = getattr(importlib.import_module(f"{__name__}.{module}"), name)
    elif name in _EXPORTS:
        # Submodules that the eager package used to expose as attributes.
        value = importlib.import_module(f"{__name__}.{name}")
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__, *_EXPORTS})
