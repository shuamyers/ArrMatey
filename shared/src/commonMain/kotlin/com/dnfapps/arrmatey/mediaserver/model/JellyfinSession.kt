package com.dnfapps.arrmatey.mediaserver.model

import com.dnfapps.arrmatey.monitoring.model.PlaybackMediaType
import com.dnfapps.arrmatey.monitoring.model.PlaybackStreamDecision
import com.dnfapps.arrmatey.monitoring.model.PlaybackStreamSession
import com.dnfapps.arrmatey.tracearr.api.model.TracearrServerType
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

@Serializable
internal data class JellyfinSession(
    @SerialName("Id") val id: String? = null,
    @SerialName("UserName") val username: String? = null,
    @SerialName("Client") val client: String? = null,
    @SerialName("DeviceName") val device: String? = null,
    @SerialName("NowPlayingItem") val item: JellyfinPlayingItem? = null,
    @SerialName("PlayState") val playState: JellyfinPlayState? = null,
) {
    fun toPlaybackStream(integration: MediaServerIntegration): PlaybackStreamSession? {
        val sessionId = id?.takeIf { it.isNotBlank() } ?: return null
        val media = item ?: return null
        val itemName = media.name?.takeIf { it.isNotBlank() } ?: return null
        val title = media.seriesName?.takeIf { it.isNotBlank() } ?: itemName
        val subtitle = itemName.takeIf { title != it }
        val position = playState?.positionTicks?.takeIf { it >= 0 }
        val duration = media.runTimeTicks?.takeIf { it > 0 }
        val decision = when (playState?.playMethod) {
            "DirectPlay" -> PlaybackStreamDecision.DirectPlay
            "DirectStream" -> PlaybackStreamDecision.DirectStream
            "Transcode" -> PlaybackStreamDecision.Transcode
            else -> PlaybackStreamDecision.Unknown
        }
        val type = when (media.type) {
            "Movie" -> PlaybackMediaType.Movie
            "Episode" -> PlaybackMediaType.Episode
            "Audio" -> PlaybackMediaType.Track
            else -> PlaybackMediaType.Other
        }

        return PlaybackStreamSession(
            sessionId = sessionId,
            instanceId = integration.id,
            instanceLabel = integration.label,
            instanceType = null,
            serverName = integration.label,
            serverType = TracearrServerType.Jellyfin,
            ratingKey = media.id,
            tmdbId = media.providerIds?.entries?.firstOrNull { it.key.equals("Tmdb", ignoreCase = true) }
                ?.value?.toLongOrNull()?.takeIf { type == PlaybackMediaType.Movie },
            mediaType = type,
            title = itemName,
            displayTitle = title,
            subtitle = subtitle,
            year = media.productionYear?.toString(),
            username = username.orEmpty(),
            userDisplayName = username.orEmpty(),
            player = client,
            device = device,
            progressPercent = if (position != null && duration != null) {
                (position.toDouble() / duration).coerceIn(0.0, 1.0).toFloat()
            } else {
                0f
            },
            progressMs = position?.div(10_000),
            totalDurationMs = duration?.div(10_000),
            state = when (playState?.isPaused) {
                true -> "paused"
                false -> "playing"
                null -> null
            },
            streamDecision = decision,
            isTranscoding = decision == PlaybackStreamDecision.Transcode,
        )
    }
}

@Serializable
internal data class JellyfinPlayingItem(
    @SerialName("Id") val id: String? = null,
    @SerialName("Name") val name: String? = null,
    @SerialName("SeriesName") val seriesName: String? = null,
    @SerialName("Type") val type: String? = null,
    @SerialName("RunTimeTicks") val runTimeTicks: Long? = null,
    @SerialName("ProductionYear") val productionYear: Int? = null,
    @SerialName("ProviderIds") val providerIds: Map<String, String>? = null,
)

@Serializable
internal data class JellyfinPlayState(
    @SerialName("PositionTicks") val positionTicks: Long? = null,
    @SerialName("IsPaused") val isPaused: Boolean? = null,
    @SerialName("PlayMethod") val playMethod: String? = null,
)
